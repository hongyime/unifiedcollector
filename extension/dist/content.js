"use strict";
(() => {
  // extension/src/shared/storage_helpers.ts
  var lsGet = (k, d) => {
    try {
      const v = localStorage.getItem(k);
      return v == null ? d : v;
    } catch (e) {
      return d;
    }
  };
  var lsSet = (k, v) => {
    try {
      localStorage.setItem(k, v);
      return true;
    } catch (e) {
      return false;
    }
  };
  var lsRemove = (k) => {
    try {
      localStorage.removeItem(k);
      return true;
    } catch (e) {
      return false;
    }
  };
  var lsNum = (k) => {
    const n = parseInt(lsGet(k, "0"), 10);
    return Number.isFinite(n) ? n : 0;
  };
  var lsBump = (k) => {
    const n = lsNum(k) + 1;
    lsSet(k, String(n));
    return n;
  };
  function lsBoundedInt(key, fallback, min, max) {
    const raw = lsGet(key, "");
    const n = raw === "" ? fallback : parseInt(raw, 10);
    if (!Number.isFinite(n)) return fallback;
    return Math.max(min, Math.min(max, n));
  }

  // extension/src/shared/throttle.ts
  var DEFAULT_THROTTLE_BACKOFF_MINS = {
    instagram: 75,
    threads: 20,
    x: 40,
    tiktok: 30,
    facebook: 30,
    lemon8: 30,
    default: 35
  };
  var _deps = null;
  function initThrottle(deps) {
    _deps = deps;
  }
  function _requireDeps() {
    if (!_deps) {
      throw new Error(
        "shared/throttle: initThrottle({ cooldownIdentity, send }) must be called before use."
      );
    }
    return _deps;
  }
  function wallKey(platform, identity) {
    const deps = _requireDeps();
    const raw = identity || deps.cooldownIdentity && deps.cooldownIdentity(platform) || "global";
    const ident = String(raw).trim().replace(/^@/, "").replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 80) || "global";
    return "uc_wall_" + platform + "_" + ident;
  }
  function wallLeftMs(platform, identity) {
    const keyed = lsNum(wallKey(platform, identity));
    const legacy = lsNum("uc_wall_" + platform);
    return Math.max(0, Math.max(keyed, legacy) - Date.now());
  }
  function setWall(platform, mins, identity) {
    lsSet(wallKey(platform, identity), String(Date.now() + mins * 6e4));
  }
  async function throttleBackoffMins(platform, fallback = DEFAULT_THROTTLE_BACKOFF_MINS.default) {
    if (platform === "instagram" && lsGet("ucIg429CooldownMinutes", "") !== "") {
      return lsBoundedInt("ucIg429CooldownMinutes", DEFAULT_THROTTLE_BACKOFF_MINS.instagram, 45, 180);
    }
    try {
      const { ucThrottleBackoffMins = {} } = await chrome.storage.local.get("ucThrottleBackoffMins");
      const raw = ucThrottleBackoffMins[platform] ?? ucThrottleBackoffMins.default;
      const n = Number(raw);
      if (Number.isFinite(n) && n >= 1) return Math.round(n);
    } catch (e) {
    }
    return DEFAULT_THROTTLE_BACKOFF_MINS[platform] || fallback;
  }
  async function applyThrottleWall(platform, reason) {
    const deps = _requireDeps();
    const mins = await throttleBackoffMins(platform);
    const wallMins = Math.max(1, Math.round(mins * (0.85 + Math.random() * 0.45)));
    const identity = deps.cooldownIdentity(platform);
    setWall(platform, wallMins, identity);
    await deps.send({ type: "wall", platform, mins: wallMins, account: identity || null, reason }).catch(() => {
    });
    return wallMins;
  }

  // extension/src/shared/cooldown.ts
  function instagramLoggedInOwner() {
    try {
      const username = window._sharedData?.config?.viewer?.username;
      if (username) return String(username).trim().replace(/^@/, "");
    } catch (e) {
    }
    const m = document.cookie.match(/ds_user_id=(\d+)/);
    return m ? m[1] : "";
  }
  function facebookLoggedInOwner() {
    try {
      const m = document.cookie.match(/c_user=(\d+)/);
      if (m) return m[1];
    } catch (e) {
    }
    return "";
  }
  function xLoggedInOwner() {
    const sources = [
      document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]'),
      document.querySelector('a[data-testid="AppTabBar_Profile_Link"]'),
      ...document.querySelectorAll('a[href^="/"][aria-label*="Profile" i]')
    ].filter((el) => el != null);
    for (const el of sources) {
      const txt = el.innerText || el.getAttribute("aria-label") || "";
      const m = txt.match(/@([A-Za-z0-9_]{1,20})/);
      if (m) return m[1];
      const href = el.getAttribute && el.getAttribute("href") || "";
      const h = href.match(/^\/([A-Za-z0-9_]{1,20})\/?$/);
      if (h && !/^(home|explore|notifications|messages|i|search)$/i.test(h[1])) return h[1];
    }
    return "";
  }
  function threadsLoggedInOwner() {
    const sources = [
      ...document.querySelectorAll('a[href^="/@"][aria-label*="Profile" i]'),
      ...document.querySelectorAll('a[href^="/@"]')
    ];
    for (const el of sources) {
      const txt = el.innerText || el.getAttribute("aria-label") || "";
      const m = txt.match(/@([A-Za-z0-9._]{1,30})/);
      if (m) return m[1];
      const href = el.getAttribute && el.getAttribute("href") || "";
      const h = href.match(/^\/@([A-Za-z0-9._]{1,30})\/?$/);
      if (h) return h[1];
    }
    return "";
  }
  function ownerFromStoredOrDom(platform, domFn) {
    const k = "uc_owner_" + platform;
    let owner = "";
    try {
      owner = (localStorage.getItem(k) || "").trim().replace(/^@/, "");
    } catch (e) {
    }
    if (!owner && typeof domFn === "function") {
      try {
        owner = (domFn() || "").trim().replace(/^@/, "");
      } catch (e) {
      }
    }
    if (owner) {
      try {
        localStorage.setItem(k, owner);
      } catch (e) {
      }
    }
    return owner || "";
  }
  function cooldownIdentity(platform, extra = {}) {
    if (platform === "instagram") return instagramLoggedInOwner();
    if (platform === "tiktok") {
      return ownerFromStoredOrDom("tiktok", () => {
        const m = location.pathname.match(/^\/@([^/?#]+)/);
        return m && m[1] ? m[1] : "";
      });
    }
    if (platform === "x") return ownerFromStoredOrDom("x", xLoggedInOwner);
    if (platform === "threads") return ownerFromStoredOrDom("threads", threadsLoggedInOwner);
    if (platform === "facebook") return ownerFromStoredOrDom("facebook", facebookLoggedInOwner);
    if (platform === "strava" && typeof extra.strava === "function") return extra.strava();
    return "";
  }

  // extension/src/native_scrapers.ts
  function cleanText(value, limit = 1e3) {
    if (typeof value !== "string") return null;
    const text = value.replace(/\s+/g, " ").trim();
    return text ? text.slice(0, limit) : null;
  }
  function absoluteHttps(raw, pageUrl) {
    if (!raw) return null;
    try {
      const url = new URL(raw, pageUrl);
      return url.protocol === "https:" ? url.href.slice(0, 2048) : null;
    } catch {
      return null;
    }
  }
  function stableId(prefix, value) {
    let hash = 2166136261;
    for (let i = 0; i < value.length; i += 1) {
      hash ^= value.charCodeAt(i);
      hash = Math.imul(hash, 16777619);
    }
    return `${prefix}_${(hash >>> 0).toString(16)}`;
  }
  function visibleText(node, limit = 1200) {
    if (!(node instanceof HTMLElement)) return null;
    return cleanText(node.innerText || node.textContent || "", limit);
  }
  function hasExplicitVerifiedBadge(node) {
    if (!node) return false;
    const candidates = [node, ...Array.from(node.querySelectorAll("[aria-label],[title]"))];
    return candidates.some((element) => [
      element.getAttribute("aria-label") || "",
      element.getAttribute("title") || ""
    ].some((label) => /\bverified\b/i.test(label) && !/\bnot\s+verified\b/i.test(label)));
  }
  function pinterestUsername(pageUrl) {
    try {
      const first = new URL(pageUrl).pathname.split("/").filter(Boolean)[0] || "";
      return /^(pin|search|ideas|_|categories|today|login|signup)$/i.test(first) ? null : cleanText(first, 100);
    } catch {
      return null;
    }
  }
  function pinterestItems(doc, pageUrl) {
    const username = pinterestUsername(pageUrl);
    const boardParts = new URL(pageUrl).pathname.split("/").filter(Boolean);
    const boardPage = boardParts.length === 2 && !(/* @__PURE__ */ new Set(["pin", "search", "ideas", "_", "_created", "_saved", "login", "signup"])).has(boardParts[0].toLowerCase()) && !(/* @__PURE__ */ new Set(["_created", "_saved"])).has(boardParts[1].toLowerCase());
    const boardId = boardPage ? boardParts.slice(0, 2).join(":") : null;
    if (username && boardParts.length === 1 && hasExplicitVerifiedBadge(
      doc.querySelector('main header, [data-test-id*="profileHeader" i]')
    )) return [];
    const pins = [];
    const seenPins = /* @__PURE__ */ new Set();
    for (const anchor of Array.from(doc.querySelectorAll('a[href*="/pin/"]'))) {
      const pinUrl = absoluteHttps(anchor.href, pageUrl);
      if (!pinUrl || !/^(?:www\.)?pinterest\.com$/i.test(new URL(pinUrl).hostname)) continue;
      const match = new URL(pinUrl).pathname.match(/\/pin\/([A-Za-z0-9_-]+)/i);
      if (!match || seenPins.has(match[1])) continue;
      seenPins.add(match[1]);
      const card = anchor.closest(
        '[data-test-id="pinWrapper"], [data-test-id="pin"], [role="listitem"], article'
      ) || anchor.parentElement;
      const image = card?.querySelector("img[src]") || null;
      const destination = Array.from(card?.querySelectorAll("a[href^='http']") || []).map((link) => absoluteHttps(link.href, pageUrl)).find((url) => url && !/(^|\.)pinterest\.com$/i.test(new URL(url).hostname)) || null;
      const boardLink = Array.from(card?.querySelectorAll("a[href]") || []).map((link) => absoluteHttps(link.href, pageUrl)).find((url) => {
        if (!url) return false;
        const parts = new URL(url).pathname.split("/").filter(Boolean);
        const reserved2 = /* @__PURE__ */ new Set(["pin", "search", "ideas", "_", "_created", "_saved", "login", "signup"]);
        return parts.length === 2 && !reserved2.has(parts[0].toLowerCase()) && !reserved2.has(parts[1].toLowerCase());
      }) || null;
      pins.push({
        type: "pin",
        id: match[1],
        username,
        url: pinUrl,
        board_url: boardLink,
        board_id: boardLink ? new URL(boardLink).pathname.split("/").filter(Boolean).slice(0, 2).join(":") : null,
        title: cleanText(anchor.getAttribute("aria-label") || card?.querySelector("h1,h2,h3,[title]")?.textContent || image?.alt, 500),
        description: visibleText(card, 800),
        image_url: absoluteHttps(image?.currentSrc || image?.src, pageUrl),
        destination_url: destination,
        author_is_verified: hasExplicitVerifiedBadge(card || null),
        metadata: { page_path: new URL(pageUrl).pathname }
      });
      if (pins.length >= 40) break;
    }
    if (boardPage && pins.length < 40) {
      const cards = Array.from(doc.querySelectorAll(
        '[data-test-id*="pinWrapper" i], [data-test-id="pin"], [data-test-id*="pinRep" i], main article'
      ));
      for (const card of cards) {
        const anchor = card.querySelector('a[href*="/pin/"]');
        const pinUrl = absoluteHttps(anchor?.href, pageUrl);
        const hrefId = pinUrl ? new URL(pinUrl).pathname.match(/\/pin\/([A-Za-z0-9_-]+)/i)?.[1] : null;
        const image = card.querySelector("img[src]");
        const imageUrl = absoluteHttps(image?.currentSrc || image?.src, pageUrl);
        const title = cleanText(card.querySelector("h1,h2,h3,[title]")?.textContent || image?.alt, 500);
        if (!imageUrl && !title) continue;
        const id = card.getAttribute("data-pin-id") || card.getAttribute("data-id") || hrefId || stableId("pin", `${pageUrl}|${imageUrl || ""}|${title || ""}`);
        if (seenPins.has(id)) continue;
        seenPins.add(id);
        const text = visibleText(card, 800);
        pins.push({
          type: "pin",
          id,
          username,
          board_id: boardId,
          board_url: pageUrl,
          title: title && title.toLowerCase() !== "pin" ? title : null,
          description: text && text.toLowerCase() !== "pin" ? text : null,
          image_url: imageUrl,
          destination_url: null,
          url: pinUrl || pageUrl,
          author_is_verified: hasExplicitVerifiedBadge(card),
          metadata: { page_path: new URL(pageUrl).pathname, permalink_available: !!pinUrl }
        });
        if (pins.length >= 40) break;
      }
    }
    const boards = [];
    const seenBoards = /* @__PURE__ */ new Set();
    const reserved = /* @__PURE__ */ new Set(["pin", "search", "ideas", "_", "_created", "_saved", "categories", "today", "login", "signup", "explore"]);
    for (const anchor of Array.from(doc.querySelectorAll("a[href]"))) {
      const href = absoluteHttps(anchor.href, pageUrl);
      if (!href || !/(^|\.)pinterest\.com$/i.test(new URL(href).hostname)) continue;
      const parts = new URL(href).pathname.split("/").filter(Boolean);
      if (parts.length !== 2 || reserved.has(parts[0].toLowerCase()) || reserved.has(parts[1].toLowerCase())) continue;
      const id = parts.map((part) => decodeURIComponent(part)).join(":");
      if (seenBoards.has(id)) continue;
      seenBoards.add(id);
      const card = anchor.closest('[data-test-id*="board" i], [role="listitem"], article') || anchor;
      const countMatch = (visibleText(card, 500) || "").match(/([\d,]+)\s+pins?\b/i);
      boards.push({
        type: "board",
        id,
        username: parts[0],
        url: href,
        title: cleanText(anchor.getAttribute("aria-label") || anchor.innerText || anchor.textContent, 500),
        pin_count: countMatch ? Number(countMatch[1].replace(/,/g, "")) : null,
        author_is_verified: hasExplicitVerifiedBadge(card),
        metadata: { page_path: new URL(pageUrl).pathname }
      });
      if (boards.length >= 10) break;
    }
    return [...pins, ...boards].slice(0, 50);
  }
  function snapchatUsername(pageUrl) {
    try {
      const pathname = new URL(pageUrl).pathname;
      const match = pathname.match(/^\/(?:add|profile)\/([^/]+)/i) || pathname.match(/^\/@([^/]+)/);
      return match ? cleanText(decodeURIComponent(match[1]), 100) : null;
    } catch {
      return null;
    }
  }
  function snapchatStoryItems(doc, pageUrl) {
    const parsed = new URL(pageUrl);
    if (!/^\/(?:add|profile)\//i.test(parsed.pathname) && !/^\/@[^/]+/.test(parsed.pathname) && !/^\/discover(?:\/|$)/i.test(parsed.pathname)) return [];
    const username = snapchatUsername(pageUrl);
    const nodes = Array.from(doc.querySelectorAll(
      '[data-story-id], [data-testid*="story" i], a[href*="/story/"], a[href*="/p/"], [aria-label*="public story" i], button[aria-label*="Profile Picture" i], main [data-testid*="discover-card" i]'
    ));
    const stories = [];
    const seen = /* @__PURE__ */ new Set();
    for (const node of nodes) {
      const card = node.closest('[data-testid*="story" i], [data-testid*="discover" i], article, [role="listitem"]') || node.parentElement || node;
      const media = card.querySelector("video") || null;
      const image = card.querySelector("img[src]") || null;
      const storyAnchor = node instanceof HTMLAnchorElement && /\/(?:story|p)\//i.test(node.pathname) ? node : card.querySelector('a[href*="/story/"], a[href*="/p/"]');
      const profileAnchor = card.querySelector('a[href*="/@"], a[href*="/add/"]');
      const storyUrl = absoluteHttps(storyAnchor?.href, pageUrl) || absoluteHttps(profileAnchor?.href, pageUrl) || pageUrl;
      const mediaUrl = absoluteHttps(media?.currentSrc, pageUrl) || absoluteHttps(media?.src, pageUrl) || absoluteHttps(media?.querySelector("source[src]")?.src, pageUrl) || absoluteHttps(image?.currentSrc || image?.src, pageUrl);
      const cardText = visibleText(card, 500);
      const title = cleanText(node.getAttribute("aria-label") || cardText, 500);
      const linkedUsername = Array.from(card.querySelectorAll('a[href*="/@"], a[href*="/add/"]')).map((link) => snapchatUsername(link.href)).find((value) => value) || null;
      const label = node.getAttribute("aria-label") || card.getAttribute("aria-label") || title || "";
      const labelUsername = label.match(/Profile Picture\s+([A-Za-z0-9._-]+)/i)?.[1] || null;
      const textUsername = (cardText || "").match(/^([A-Za-z0-9._-]{1,100})\s+\d+\s*(?:m|h|d|w)\s+ago\b/i)?.[1] || null;
      const rawId = node.getAttribute("data-story-id") || node.getAttribute("data-item-id") || storyUrl.match(/\/(?:story|p)\/([^/?#]+)/i)?.[1] || "";
      const storyUsername = username || linkedUsername || labelUsername || textUsername;
      const canonicalStoryUrl = storyUrl === pageUrl && storyUsername ? `https://www.snapchat.com/@${encodeURIComponent(storyUsername)}` : storyUrl;
      const mediaPath = mediaUrl ? new URL(mediaUrl).pathname : "";
      const stableTitle = cleanText((title || "").replace(/\s+\d+\s*(?:m|h|d|w)\s+ago\s*$/i, ""), 500);
      const id = cleanText(rawId, 200) || stableId("story", mediaPath ? `${storyUsername || "public"}|${mediaPath}` : `${storyUsername || "public"}|${canonicalStoryUrl}|${stableTitle || ""}`);
      if (seen.has(id) || !mediaUrl && !title) continue;
      seen.add(id);
      const time = node.querySelector("time[datetime]")?.dateTime || null;
      stories.push({
        type: "story",
        id,
        username: storyUsername,
        title,
        url: canonicalStoryUrl,
        media_url: mediaUrl,
        thumbnail_url: absoluteHttps(image?.currentSrc || image?.src, pageUrl) || absoluteHttps(media?.poster, pageUrl) || absoluteHttps(media?.querySelector("source[src]")?.src, pageUrl),
        posted_at: time,
        expires_at: null,
        author_is_verified: hasExplicitVerifiedBadge(card),
        metadata: { page_path: parsed.pathname, visible_public_story: true }
      });
      if (stories.length >= 25) break;
    }
    return stories;
  }
  function airbnbHostItem(doc, pageUrl, container, preferredAnchor) {
    const anchor = preferredAnchor || (container instanceof HTMLAnchorElement && /\/users\/(?:show|profile)\//i.test(container.pathname) ? container : container.querySelector('a[href*="/users/show/"], a[href*="/users/profile/"]'));
    const hostUrl = absoluteHttps(anchor?.href, pageUrl);
    if (!hostUrl) return null;
    const parsed = new URL(hostUrl);
    const idMatch = parsed.pathname.match(/\/users\/(?:show|profile)\/([^/?#]+)/i);
    if (!idMatch) return null;
    const hostId = decodeURIComponent(idMatch[1]);
    const text = visibleText(container, 1500) || "";
    const pageHeadings = Array.from(doc.querySelectorAll("h1,h2,h3"));
    const hostHeadingIndex = pageHeadings.findIndex((heading) => /^meet your host$/i.test(cleanText(heading.textContent, 200) || ""));
    const hostNameHeading = hostHeadingIndex >= 0 ? pageHeadings.slice(hostHeadingIndex + 1).find((heading) => cleanText(heading.textContent, 200)) : null;
    const rating = text.match(/\b([0-5](?:\.\d{1,2})?)\s*(?:·|\()\s*[\d,]+\s+reviews?\b/i) || text.match(/\b([0-5](?:\.\d{1,2})?)\s+out of 5\b/i);
    const reviews = text.match(/\b([\d,]+)\s+reviews?\b/i);
    const yearsHosting = text.match(/\b(\d{1,2}\s+years?\s+hosting)\b/i);
    const image = anchor?.querySelector("img[src]") || null;
    return {
      type: "host",
      id: hostId,
      url: hostUrl,
      display_name: cleanText(hostNameHeading?.textContent || anchor?.innerText || image?.alt, 300),
      avatar_url: absoluteHttps(image?.currentSrc || image?.src, pageUrl),
      rating: rating ? Number(rating[1]) : null,
      reviews_count: reviews ? Number(reviews[1].replace(/,/g, "")) : null,
      host_since: yearsHosting ? yearsHosting[1] : null,
      metadata: { page_path: new URL(pageUrl).pathname }
    };
  }
  function isAirbnbWishlistPage(pageUrl) {
    try {
      const parsed = new URL(pageUrl);
      return /(^|\.)airbnb\.(com|com\.sg|co\.uk|co\.kr)$/i.test(parsed.hostname) && /(?:^|\/)wishlists?(?:\/|$)/i.test(parsed.pathname);
    } catch {
      return false;
    }
  }
  function isAirbnbHomePage(pageUrl) {
    try {
      const parsed = new URL(pageUrl);
      return /(^|\.)airbnb\.(com|com\.sg|co\.uk|co\.kr)$/i.test(parsed.hostname) && (parsed.pathname === "/" || parsed.pathname === "");
    } catch {
      return false;
    }
  }
  function airbnbListingItem(doc, pageUrl, anchor, card) {
    const listingUrl = absoluteHttps(anchor.href, pageUrl);
    if (!listingUrl || !/(^|\.)airbnb\.(com|com\.sg|co\.uk|co\.kr)$/i.test(new URL(listingUrl).hostname)) return null;
    const match = new URL(listingUrl).pathname.match(/\/rooms\/(\d+)/i);
    if (!match) return null;
    const text = visibleText(card, 1800) || "";
    const titleNode = card.querySelector("h1,h2,h3,[data-testid*='title' i]");
    const image = card.querySelector("img[src]");
    const rating = text.match(/\b([0-5](?:\.\d)?)\s*(?:·|\()\s*[\d,]+\s+reviews?\b/i) || text.match(/\bRated\s+([0-5](?:\.\d)?)/i);
    const reviews = text.match(/\b([\d,]+)\s+reviews?\b/i);
    const bedrooms = text.match(/\b(\d+(?:\.\d+)?)\s+bedrooms?\b/i);
    const bathrooms = text.match(/\b(\d+(?:\.\d+)?)\s+bathrooms?\b/i);
    const guests = text.match(/\b(\d+)\s+guests?\b/i);
    const host = airbnbHostItem(doc, pageUrl, card);
    return {
      type: "listing",
      id: match[1],
      url: listingUrl,
      host_id: host?.id || null,
      host_name: host?.display_name || null,
      host_profile_url: host?.url || null,
      title: cleanText(titleNode?.textContent || anchor.getAttribute("aria-label") || image?.alt, 500),
      location: cleanText(card.querySelector('[data-testid*="location" i]')?.textContent || null, 500),
      image_url: absoluteHttps(image?.currentSrc || image?.src, pageUrl),
      rating: rating ? Number(rating[1]) : null,
      reviews_count: reviews ? Number(reviews[1].replace(/,/g, "")) : null,
      property_type: null,
      bedrooms: bedrooms ? Number(bedrooms[1]) : null,
      bathrooms: bathrooms ? Number(bathrooms[1]) : null,
      max_guests: guests ? Number(guests[1]) : null,
      metadata: {
        page_path: new URL(pageUrl).pathname,
        ...isAirbnbWishlistPage(pageUrl) ? { collection_source: "airbnb_wishlist" } : {},
        ...isAirbnbHomePage(pageUrl) ? { collection_source: "airbnb_homepage" } : {}
      }
    };
  }
  function airbnbCardVisibleInViewport(card) {
    if (!(card instanceof HTMLElement)) return false;
    const rect = card.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0 || rect.bottom <= 0 || rect.right <= 0 || rect.top >= window.innerHeight || rect.left >= window.innerWidth) return false;
    for (let current = card; current; current = current.parentElement) {
      if (current.getAttribute("aria-hidden") === "true") return false;
      const style = window.getComputedStyle(current);
      if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse" || Number(style.opacity) === 0) return false;
    }
    return true;
  }
  function airbnbItems(doc, pageUrl) {
    const parsed = new URL(pageUrl);
    const output = [];
    const seenListings = /* @__PURE__ */ new Set();
    const roomId = parsed.pathname.match(/\/rooms\/(\d+)/i)?.[1];
    if (roomId) {
      const main = doc.querySelector("main") || doc.body;
      const anchor = doc.querySelector(`a[href*="/rooms/${roomId}"]`) || document.createElement("a");
      if (!anchor.href) anchor.href = pageUrl;
      const item = airbnbListingItem(doc, pageUrl, anchor, main);
      if (item) {
        seenListings.add(String(item.id));
        output.push(item);
        const profileLink = Array.from(doc.querySelectorAll('a[href*="/users/show/"], a[href*="/users/profile/"]')).find((candidate) => /host full profile/i.test(candidate.getAttribute("aria-label") || candidate.innerText || "")) || null;
        const hostContainer = profileLink?.closest("section") || profileLink?.parentElement?.parentElement || main;
        const host = airbnbHostItem(doc, pageUrl, hostContainer, profileLink) || airbnbHostItem(doc, pageUrl, main);
        if (host) output.push(host);
      }
    }
    const wishlistPage = isAirbnbWishlistPage(pageUrl);
    const homePage = isAirbnbHomePage(pageUrl);
    if (/\/s\//i.test(parsed.pathname) || wishlistPage || homePage) {
      const listingRoot = wishlistPage ? doc.querySelector("main") || doc.body : doc;
      for (const anchor of Array.from(listingRoot.querySelectorAll('a[href*="/rooms/"]'))) {
        const card = anchor.closest('[data-testid="card-container"], [data-testid*="listing-card" i], article, li') || anchor.parentElement || anchor;
        if (homePage && !airbnbCardVisibleInViewport(card)) continue;
        const item = airbnbListingItem(doc, pageUrl, anchor, card);
        if (!item || seenListings.has(String(item.id))) continue;
        seenListings.add(String(item.id));
        output.push(item);
        if (output.length >= 30) break;
      }
    }
    if (/\/users\/(?:show|profile)\//i.test(parsed.pathname)) {
      const main = doc.querySelector("main") || doc.body;
      const id = parsed.pathname.match(/\/users\/(?:show|profile)\/([^/?#]+)/i)?.[1];
      if (id) {
        const text = visibleText(main, 1500) || "";
        const reviews = text.match(/\b([\d,]+)\s+reviews?\b/i);
        const rating = text.match(/\b([0-5](?:\.\d)?)\b[^\n]{0,50}\breviews?\b/i);
        const image = main.querySelector("img[src]");
        output.push({
          type: "host",
          id: decodeURIComponent(id),
          url: pageUrl,
          display_name: cleanText(main.querySelector("h1,h2")?.textContent, 300),
          avatar_url: absoluteHttps(image?.currentSrc || image?.src, pageUrl),
          rating: rating ? Number(rating[1]) : null,
          reviews_count: reviews ? Number(reviews[1].replace(/,/g, "")) : null,
          host_since: null,
          metadata: { page_path: parsed.pathname }
        });
      }
    }
    return output.slice(0, 30);
  }
  function extractNativePageItems(platform, doc, pageUrl) {
    try {
      if (platform === "pinterest") return pinterestItems(doc, pageUrl);
      if (platform === "snapchat") return snapchatStoryItems(doc, pageUrl);
      if (platform === "airbnb") return airbnbItems(doc, pageUrl);
    } catch {
      return [];
    }
    return [];
  }
  function nativePageMatchesTarget(platform, pageUrl, targetUrl) {
    try {
      const page = new URL(pageUrl);
      const target = new URL(targetUrl);
      if (platform === "airbnb") {
        const pageId = page.pathname.match(/\/(rooms|users\/(?:show|profile))\/([^/?#]+)/i);
        const targetId = target.pathname.match(/\/(rooms|users\/(?:show|profile))\/([^/?#]+)/i);
        return Boolean(pageId && targetId && pageId[1].toLowerCase() === targetId[1].toLowerCase() && pageId[2] === targetId[2]);
      }
      if (platform === "snapchat") {
        const identity = (pathname) => {
          const match = pathname.match(/^\/(?:add|profile)\/([^/]+)/i) || pathname.match(/^\/@([^/]+)/);
          return match ? `profile:${decodeURIComponent(match[1]).replace(/^@/, "").toLowerCase()}` : (pathname.replace(/\/+$/, "") || "/").toLowerCase();
        };
        const pageHost2 = page.hostname.toLowerCase().replace(/^www\./, "");
        const targetHost2 = target.hostname.toLowerCase().replace(/^www\./, "");
        return pageHost2 === targetHost2 && identity(page.pathname) === identity(target.pathname);
      }
      if (platform === "pinterest") {
        const pageHost2 = page.hostname.toLowerCase().replace(/^www\./, "");
        const targetHost2 = target.hostname.toLowerCase().replace(/^www\./, "");
        const targetPath = target.pathname.replace(/\/+$/, "") || "/";
        const pagePath = page.pathname.replace(/\/+$/, "") || "/";
        const profileRedirect = pagePath.match(/^(\/[^/]+)\/(?:_created|_saved)$/i);
        return pageHost2 === targetHost2 && (pagePath === targetPath || profileRedirect?.[1] === targetPath);
      }
      const pageHost = page.hostname.toLowerCase().replace(/^www\./, "");
      const targetHost = target.hostname.toLowerCase().replace(/^www\./, "");
      const cleanPath = (pathname) => pathname.replace(/\/+$/, "") || "/";
      return pageHost === targetHost && cleanPath(page.pathname) === cleanPath(target.pathname);
    } catch {
      return false;
    }
  }
  function nativePageUsername(platform, pageUrl) {
    try {
      const parsed = new URL(pageUrl);
      if (platform === "pinterest") return pinterestUsername(pageUrl);
      if (platform === "snapchat") return snapchatUsername(pageUrl);
      if (platform === "airbnb") {
        return parsed.pathname.match(/\/users\/(?:show|profile)\/([^/?#]+)/i)?.[1] || null;
      }
    } catch {
      return null;
    }
    return null;
  }

  // extension/src/shared/ingest_client.ts
  var DEFAULT_INGEST = "http://127.0.0.1:8765";
  var DEFAULT_CONTROL = "http://127.0.0.1:8700";
  var _cachedIngestBase = null;
  var _cachedControlBase = null;
  var _cacheListenerAttached = false;
  function safeEndpointBase(value, fallback) {
    if (typeof value !== "string" || !value.trim()) return fallback;
    try {
      const url = new URL(value.trim());
      const host = url.hostname.toLowerCase();
      const isLoopback = host === "127.0.0.1" || host === "localhost" || host === "[::1]" || host === "::1";
      if (url.protocol !== "https:" && !(url.protocol === "http:" && isLoopback) || url.username || url.password || url.search || url.hash) return fallback;
      return url.toString().replace(/\/$/, "");
    } catch (_) {
      return fallback;
    }
  }
  function _attachCacheListener() {
    if (_cacheListenerAttached) return;
    try {
      chrome.storage.onChanged.addListener((changes, area) => {
        if (area !== "local") return;
        if (changes.ingestBase) _cachedIngestBase = safeEndpointBase(changes.ingestBase.newValue, DEFAULT_INGEST);
        if (changes.controlBase) _cachedControlBase = safeEndpointBase(changes.controlBase.newValue, DEFAULT_CONTROL);
      });
      _cacheListenerAttached = true;
    } catch (e) {
    }
  }
  _attachCacheListener();
  async function getBridgeSecret() {
    try {
      const stored = await chrome.storage.local.get("uc_bridge_secret");
      const secret = stored && stored.uc_bridge_secret;
      return typeof secret === "string" ? secret.trim() : "";
    } catch (e) {
      return "";
    }
  }
  async function bridgeHeaders() {
    const secret = await getBridgeSecret();
    return secret ? { "X-UC-Bridge-Secret": secret } : {};
  }

  // extension/src/shared/social_comments.ts
  var MAX_WALK_DEPTH = 64;
  function numOrNull(value) {
    const n = typeof value === "string" ? Number(value) : value;
    return typeof n === "number" && Number.isFinite(n) ? n : null;
  }
  function strOrNull(value) {
    if (typeof value === "string" && value.trim()) return value;
    if (typeof value === "number" && Number.isFinite(value)) return String(value);
    return null;
  }
  function findCommentsMedia(root) {
    const found = [];
    const seen = /* @__PURE__ */ new WeakSet();
    const visit = (node, depth) => {
      if (!node || typeof node !== "object" || depth > MAX_WALK_DEPTH) return;
      if (seen.has(node)) return;
      seen.add(node);
      if (Array.isArray(node)) {
        for (const el of node) visit(el, depth + 1);
        return;
      }
      const obj = node;
      const media = obj.comments_media;
      if (media && typeof media === "object" && media.comments_connection) {
        found.push(media);
      }
      for (const key of Object.keys(obj)) visit(obj[key], depth + 1);
    };
    visit(root, 0);
    return found;
  }
  function igCommentsFromJsonTexts(jsonTexts) {
    const batches = /* @__PURE__ */ new Map();
    for (const text of jsonTexts) {
      if (typeof text !== "string" || !text.includes("comments_connection")) continue;
      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch {
        continue;
      }
      for (const media of findCommentsMedia(parsed)) {
        const pk = String(media.id || media.pk || "").replace(/^POLARIS_/, "");
        const ownerPk = strOrNull(media.user && (media.user.id || media.user.pk));
        if (!/^\d+$/.test(pk) || !ownerPk || !/^\d+$/.test(ownerPk)) continue;
        const postId = `${pk}_${ownerPk}`;
        const edges = media.comments_connection && Array.isArray(media.comments_connection.edges) ? media.comments_connection.edges : [];
        const rows = batches.get(postId) || /* @__PURE__ */ new Map();
        for (const edge of edges) {
          const node = edge && edge.node;
          if (!node || typeof node !== "object") continue;
          const cid = strOrNull(node.pk || node.id);
          const body = typeof node.text === "string" ? node.text : "";
          if (!cid || !body.trim()) continue;
          const user = node.user && typeof node.user === "object" ? node.user : {};
          if (user.is_verified === true) continue;
          const parent = strOrNull(node.parent_comment_id);
          rows.set(cid, {
            platform_comment_id: cid,
            author_username: strOrNull(user.username),
            author_platform_id: strOrNull(user.pk || user.id),
            text: body,
            like_count: numOrNull(node.comment_like_count),
            created_at: numOrNull(node.created_at),
            is_reply: Boolean(parent),
            parent_comment_id: parent
          });
        }
        if (rows.size) batches.set(postId, rows);
      }
    }
    return [...batches].map(([post_id, rows]) => ({ post_id, comments: [...rows.values()] }));
  }
  function tiktokUserIsVerified(user) {
    if (!user || typeof user !== "object") return false;
    if (user.verified === true || user.is_verified === true) return true;
    if (typeof user.custom_verify === "string" && user.custom_verify.trim()) return true;
    if (typeof user.enterprise_verify_reason === "string" && user.enterprise_verify_reason.trim()) return true;
    return Number(user.verification_type || 0) > 0;
  }
  function tiktokCommentsFromApi(data) {
    const payload = data && typeof data === "object" ? data : {};
    if (payload.status_code !== void 0 && Number(payload.status_code) !== 0) return [];
    const list = Array.isArray(payload.comments) ? payload.comments : [];
    const out = [];
    for (const c of list) {
      if (!c || typeof c !== "object") continue;
      const cid = strOrNull(c.cid || c.comment_id);
      const body = typeof c.text === "string" ? c.text : "";
      if (!cid || !body.trim()) continue;
      const user = c.user && typeof c.user === "object" ? c.user : {};
      if (tiktokUserIsVerified(user)) continue;
      const avatar = user.avatar_thumb;
      const avatarUrl = typeof avatar === "string" ? avatar : avatar && Array.isArray(avatar.url_list) && typeof avatar.url_list[0] === "string" ? avatar.url_list[0] : null;
      const replyTo = strOrNull(c.reply_id);
      out.push({
        platform_comment_id: cid,
        author_username: strOrNull(user.unique_id || user.uniqueId),
        author_nickname: strOrNull(user.nickname),
        author_avatar_url: avatarUrl,
        text: body,
        like_count: numOrNull(c.digg_count),
        reply_count: numOrNull(c.reply_comment_total),
        parent_comment_id: replyTo && replyTo !== "0" ? replyTo : null,
        created_at: numOrNull(c.create_time)
      });
    }
    return out;
  }

  // extension/src/content.ts
  (() => {
    const UC_CONTENT_VERSION = (() => {
      try {
        return chrome.runtime.getManifest && chrome.runtime.getManifest().version || "unknown";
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
      running: true
    };
    function ucContentScriptCurrent() {
      try {
        const state = globalThis.__UC_CONTENT_SCRIPT_ACTIVE__;
        return !!state && state.token === UC_CONTENT_INSTALL_ID && state.running === true;
      } catch (e) {
        return false;
      }
    }
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const jitter = (base) => base + Math.random() * base;
    function cooldownIdentity2(platform) {
      return cooldownIdentity(platform, { strava: stravaLoggedInOwner });
    }
    initThrottle({
      cooldownIdentity: cooldownIdentity2,
      send: (msg) => send(msg)
    });
    function human(base) {
      let ms = base * (0.8 + Math.random() * 1.4);
      if (Math.random() < 0.18) ms += 5e3 + Math.random() * 15e3;
      if (Math.random() < 0.05) ms += 45e3 + Math.random() * 105e3;
      return Math.round(ms);
    }
    const hsleep = (base) => sleep(human(base));
    function shuffle(a) {
      for (let i = a.length - 1; i > 0; i--) {
        const j = Math.random() * (i + 1) | 0;
        [a[i], a[j]] = [a[j], a[i]];
      }
      return a;
    }
    const DEFAULT_SEND_TIMEOUT_MS = 45e3;
    const SEND_TIMEOUT_MS_BY_TYPE = {
      ingest: 12e4,
      posts: 6e4,
      comments: 6e4,
      profile: 6e4,
      users: 6e4,
      seed: 6e4,
      strava_streams: 6e4,
      stravaRouteVisit: 6e4,
      pageHealth: 2e4,
      loopStatus: 15e3,
      cycleReport: 2e4,
      log: 1e4,
      wall: 15e3,
      tabReady: 15e3
    };
    const RETRYABLE_SEND_TIMEOUT_TYPES = /* @__PURE__ */ new Set([
      "getTargets",
      "getXProfileTarget",
      "getTikTokRevisitTarget",
      "getBrowserMediaRevisitTarget",
      "getStravaRouteQueue",
      "getNativeScrapeTarget",
      "getNativeScrapeState",
      "igCooldown"
    ]);
    function deadlineError(name, message) {
      const err = new Error(message);
      err.name = name;
      return err;
    }
    async function withDeadline(promise, timeoutMs, message, name = "UCDeadlineTimeout") {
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
    function sendTimeoutMs(msg, explicitTimeoutMs) {
      if (Number.isFinite(Number(explicitTimeoutMs)) && Number(explicitTimeoutMs) > 0) {
        return Number(explicitTimeoutMs);
      }
      const type = String(msg && msg.type || "");
      return SEND_TIMEOUT_MS_BY_TYPE[type] || DEFAULT_SEND_TIMEOUT_MS;
    }
    const DIRECT_INGEST_BASE = "http://127.0.0.1:8765";
    const DIRECT_FETCH_CSP_BLOCKED = /* @__PURE__ */ new Set(["instagram", "threads", "facebook"]);
    function directFetchAllowed() {
      const p = currentPlatform();
      return !(p && p.id && DIRECT_FETCH_CSP_BLOCKED.has(p.id));
    }
    const DEFAULT_DIRECT_SEND_TIMEOUT_MS = 2e4;
    const DIRECT_SEND_TIMEOUT_MS_BY_TYPE = {
      ingest: 45e3,
      posts: 2e4,
      comments: 2e4,
      profile: 2e4,
      users: 2e4,
      strava_streams: 3e4,
      nativeScrape: 3e4,
      getNativeScrapeTarget: 1e4,
      pageHealth: 15e3,
      loopStatus: 1e4,
      cycleReport: 1e4,
      log: 7e3
    };
    function directPlatform(msg) {
      const current = currentPlatform();
      const raw = String(msg && msg.platform || "").trim().toLowerCase();
      if (current && current.id) {
        if (!raw || raw === String(current.label || "").toLowerCase()) return current.id;
        if (raw === current.id) return current.id;
      }
      return raw || current && current.id || "unknown";
    }
    function withDirectVersion(payload) {
      return { ...payload, extension_version: UC_CONTENT_VERSION };
    }
    function directSendTimeoutMs(msg) {
      const type = String(msg && msg.type || "");
      return DIRECT_SEND_TIMEOUT_MS_BY_TYPE[type] || DEFAULT_DIRECT_SEND_TIMEOUT_MS;
    }
    function directHeartbeatPayload(msg, error, status) {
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
        text_sample: msg.msg ? String(msg.msg).slice(0, 260) : null
      });
    }
    function directFallbackRequest(msg, error) {
      const type = String(msg && msg.type || "");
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
            content_counts: msg.content_counts || null
          })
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
            probe_meta: { ...msg.probe_meta || {}, direct_fallback: true }
          })
        };
      }
      const jsonRoutes = {
        discover: ["/social/discover", { platform, source: msg.source, hop: msg.hop, discovered: msg.discovered }],
        targetStatus: ["/social/target-status", { platform, username: msg.username, status: msg.status, reason: msg.reason || null }],
        posts: ["/social/posts", {
          platform,
          username: msg.username,
          collection_surface: msg.collection_surface || inferCollectionSurface(msg),
          posts: msg.posts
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
          point_count: msg.point_count || null
        }],
        nativeScrape: ["/social/native-scrape", {
          platform,
          target_id: msg.target_id ?? null,
          page_url: msg.page_url || location.href,
          username: msg.username || null,
          status: msg.status || "success",
          items: Array.isArray(msg.items) ? msg.items : []
        }]
      };
      if (!jsonRoutes[type]) return null;
      return { path: jsonRoutes[type][0], payload: withDirectVersion(jsonRoutes[type][1]) };
    }
    async function trySwFetchProxy(request) {
      try {
        const proxy = await withDeadline(
          chrome.runtime.sendMessage({
            type: "swFetchProxy",
            path: request.path,
            payload: request.payload
          }),
          DIRECT_SEND_TIMEOUT_MS_BY_TYPE.swFetchProxy || 15e3,
          "swFetchProxy message timed out after 15s",
          "UCSwFetchProxyTimeout"
        );
        if (proxy && proxy.ok !== void 0) {
          return {
            ok: !!proxy.ok,
            direct_fallback: true,
            proxied: true,
            status: proxy.status,
            ...proxy.body || {}
          };
        }
      } catch (_) {
      }
      return null;
    }
    async function directSendFallback(msg, error) {
      const request = directFallbackRequest(msg, error);
      if (!request) return null;
      const type = String(msg && msg.type || "message");
      const timeoutMs = directSendTimeoutMs(msg);
      if (!directFetchAllowed()) {
        const proxied = await trySwFetchProxy(request);
        return proxied;
      }
      try {
        const response = await withDeadline(
          fetch(DIRECT_INGEST_BASE + request.path, {
            method: "POST",
            headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
            body: JSON.stringify(request.payload)
          }),
          timeoutMs,
          `${type} direct fallback timed out after ${Math.ceil(timeoutMs / 1e3)}s`,
          "UCDirectSendTimeout"
        );
        const body = await response.json().catch(() => ({}));
        return { ok: response.ok, direct_fallback: true, status: response.status, ...body };
      } catch (directError) {
        const proxied = await trySwFetchProxy(request);
        if (proxied) return proxied;
        throw directError;
      }
    }
    async function send(msg, { retries = 1, timeoutMs = null } = {}) {
      if (msg && (msg.type === "posts" || msg.type === "ingest")) {
        msg = { ...msg, collection_surface: msg.collection_surface || inferCollectionSurface(msg) };
      }
      for (let i = 0; ; i++) {
        try {
          const ms = sendTimeoutMs(msg, timeoutMs);
          const type = msg && msg.type || "message";
          return await withDeadline(
            chrome.runtime.sendMessage(msg),
            ms,
            `${type} message timed out after ${Math.ceil(ms / 1e3)}s`,
            "UCSendTimeout"
          );
        } catch (e) {
          const channelTransient = /message channel closed|Could not establish|Receiving end does not exist|Extension context invalidated/i.test(
            e.message || ""
          );
          const retryableTimeout = e.name === "UCSendTimeout" && RETRYABLE_SEND_TIMEOUT_TYPES.has(String(msg && msg.type || ""));
          const transient = channelTransient || retryableTimeout;
          if (!transient || i >= retries) {
            const fallback = await directSendFallback(msg, e).catch(() => null);
            if (fallback) return fallback;
            if (/Extension context invalidated/i.test(e.message || "")) return null;
            throw e;
          }
          await sleep(400);
        }
      }
    }
    function inferCollectionSurface(msg) {
      const aliases = /* @__PURE__ */ new Map([
        ["for you", "for_you"],
        ["foryou", "for_you"],
        ["fyp", "for_you"],
        ["home/foryou", "for_you"],
        ["home/for-you", "for_you"],
        ["following", "following"],
        ["home/following", "following"],
        ["explore", "explore"],
        ["topic", "topic"],
        ["search", "search"],
        ["home", "home"],
        ["profile", "profile"],
        ["message", "message_stream"],
        ["messages", "message_stream"],
        ["dm", "message_stream"]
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
    function clog(level, msg, platform) {
      send({ type: "log", level, msg, platform }).catch(() => {
      });
    }
    function sendSideEffect(msg, platform, label, options = {}) {
      send(msg, options).catch((e) => {
        const detail = e && e.message ? e.message : String(e || "unknown error");
        if (label) clog("warn", `${label} skipped: ${detail}`, platform);
      });
    }
    const PAGE_HEALTH_REPORT_GAP_MS = 6e4;
    const WALL_LOG_GAP_MS = 10 * 6e4;
    const LAST_PAGE_HEALTH_REPORT = {};
    const LAST_WALL_LOG_AT = {};
    const PAGE_RECOVERY_ENABLED = /* @__PURE__ */ new Set(["facebook", "instagram", "lemon8", "tiktok", "threads", "x"]);
    const RECOVERABLE_PAGE_SHELL_PATTERNS = {
      facebook: [
        { reason: "login_shell", re: /\b(log\s*in\s+to\s+facebook|email\s+address\s+or\s+mobile\s+number|forgotten\s+password|create\s+new\s+account)\b/i, lowContent: true }
      ],
      instagram: [
        { reason: "login_shell", re: /\b(log\s*in\s+to\s+instagram|mobile\s+number,\s*username\s+or\s+email|log\s*in\s+with\s+facebook|create\s+new\s+account)\b/i, lowContent: true }
      ],
      tiktok: [
        { reason: "sorry_could_not_show_page", re: /sorry,?\s*we\s+couldn(?:'|\u2019)?t\s+show\s+that\s+page/i },
        { reason: "could_not_show_page", re: /couldn(?:'|\u2019)?t\s+show\s+(?:this|that)\s+page/i },
        { reason: "page_not_available", re: /this\s+page\s+isn(?:'|\u2019)?t\s+available/i },
        { reason: "page_not_found", re: /page\s+not\s+found/i },
        { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
        { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
        { reason: "no_internet_connection", re: /no\s+internet\s+connection/i, lowContent: true },
        { reason: "video_unavailable", re: /video\s+currently\s+unavailable/i, lowContent: true }
      ],
      lemon8: [
        { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
        { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
        { reason: "feed_empty_state", re: /\b(no\s+more|no\s+content|refresh)\b/i, lowContent: true },
        // Lemon8's SPA renders "Not found" when a /feed/<category> path is stale
        // (route removed by the app). The page is HTTP 200 so a plain reload keeps
        // the same broken URL — background.js runPageRecovery navigates the tab to
        // platform.url instead of reloading when the reason is "not_found".
        { reason: "not_found", re: /\bnot\s+found\b/i, lowContent: true }
      ],
      threads: [
        { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
        { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
        { reason: "page_not_available", re: /this\s+page\s+isn(?:'|\u2019)?t\s+available/i, lowContent: true },
        { reason: "login_shell", re: /\b(log\s*in|continue\s+with\s+instagram)\b/i, lowContent: true }
      ],
      default: [
        { reason: "page_not_available", re: /this\s+page\s+isn(?:'|\u2019)?t\s+available/i },
        { reason: "page_not_found", re: /page\s+not\s+found/i },
        { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
        { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
        { reason: "no_internet_connection", re: /no\s+internet\s+connection/i, lowContent: true }
      ]
    };
    function pageContentCounts() {
      try {
        return {
          articles: document.querySelectorAll("article").length,
          videos: document.querySelectorAll("video").length,
          images: document.querySelectorAll("img[src], img[srcset]").length,
          links: document.querySelectorAll("a[href]").length
        };
      } catch (e) {
        return { articles: 0, videos: 0, images: 0, links: 0 };
      }
    }
    function visiblePageText() {
      try {
        const focused = [...document.querySelectorAll('[role="alert"], [data-e2e*="error" i], [data-e2e*="empty" i], h1, h2, button')].map((el) => (el.innerText || el.textContent || "").trim()).filter(Boolean).slice(0, 80).join("\n");
        const body = document.body && document.body.innerText ? document.body.innerText.slice(0, 9e3) : "";
        return [document.title || "", focused, body].filter(Boolean).join("\n");
      } catch (e) {
        return document.title || "";
      }
    }
    function compactSample(text) {
      return String(text || "").replace(/\s+/g, " ").trim().slice(0, 260);
    }
    function detectRecoverableUrlShell(platformId) {
      if (platformId === "x" && /[?&]failedScript(?:=|&|$)/i.test(location.search || "")) {
        return {
          reason: "failed_script_url",
          sample: compactSample(location.href),
          content_counts: pageContentCounts()
        };
      }
      return null;
    }
    function detectRecoverablePageShell(platformId) {
      if (!PAGE_RECOVERY_ENABLED.has(platformId)) return null;
      const urlShell = detectRecoverableUrlShell(platformId);
      if (urlShell) return urlShell;
      const counts = pageContentCounts();
      const text = visiblePageText();
      if (platformId === "x") {
        const pageAgeMs = (() => {
          try {
            return Number(performance.now && performance.now()) || 0;
          } catch (e) {
            return 0;
          }
        })();
        const blankSpaShell = pageAgeMs > 2e4 && counts.articles === 0 && counts.videos === 0 && counts.links < 3 && String(text || "").trim().length < 20;
        if (blankSpaShell) {
          return {
            reason: "x_blank_spa_shell",
            sample: compactSample(document.title || location.href),
            content_counts: counts
          };
        }
      }
      if (!text) return null;
      const usefulNodes = counts.articles + counts.videos + counts.images;
      const lowContent = usefulNodes < 4 && counts.links < 40;
      const patterns = [...RECOVERABLE_PAGE_SHELL_PATTERNS[platformId] || [], ...RECOVERABLE_PAGE_SHELL_PATTERNS.default];
      for (const pat of patterns) {
        if (pat.re.test(text) && (!pat.lowContent || lowContent)) {
          return { reason: pat.reason, sample: compactSample(text), content_counts: counts };
        }
      }
      return null;
    }
    async function reportRecoverablePageShell(p, shell) {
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
        content_counts: shell.content_counts
      }).catch(() => null);
    }
    function recoverablePageActionIsSafe(platformId, el) {
      if (platformId !== "x") return true;
      if (!el || !el.matches) return false;
      if (el.matches("a[href]")) return false;
      if (el.closest && el.closest("form") || el.form) return false;
      return true;
    }
    function findRecoverablePageActionButton(platformId) {
      const candidates = [
        ...document.querySelectorAll('button, [role="button"], a[href]')
      ];
      return candidates.find((el) => {
        if (!recoverablePageActionIsSafe(platformId, el)) return false;
        const text = String(el.innerText || el.textContent || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
        if (!text || text.length > 80) return false;
        return /^(try again|retry|reload|refresh)$/i.test(text) || /\b(try again|retry|reload|refresh)\b/i.test(text);
      }) || null;
    }
    function switchXHostForRecoverableShell(shell) {
      if (!shell || !/failed_script|blank_spa|try_again|something_went_wrong|no_internet|page_not_available|page_not_found/i.test(shell.reason || "")) {
        return false;
      }
      const navKey = `uc_x_shell_nav_${shell.reason || "shell"}`;
      const stepKey = "uc_x_shell_global_step";
      const lastNav = lsNum(navKey);
      const minNavGapMs = /try_again/i.test(shell.reason || "") ? 5 * 6e4 : 3 * 6e4;
      if (lastNav && Date.now() - lastNav < minNavGapMs) return false;
      lsSet(navKey, String(Date.now()));
      const stamp = Math.floor(Date.now() / 1e3);
      const owner = ownerFromStoredOrDom("x", xLoggedInOwner);
      const reason = String(shell.reason || "");
      const isGenericShell = /try_again|something_went_wrong|no_internet/i.test(reason);
      const targets = isGenericShell ? [
        `https://x.com/home?uc_recover=${stamp}`,
        `https://x.com/explore?uc_recover=${stamp}`,
        `https://x.com/home?uc_recover=${stamp}`
      ] : [
        `https://x.com/explore?uc_recover=${stamp}`,
        `https://x.com/home?uc_recover=${stamp}`,
        ...owner ? ["https://x.com/" + encodeURIComponent(owner) + "?uc_recover=" + stamp] : []
      ];
      const step = lsNum(stepKey) % targets.length;
      lsSet(stepKey, String(step + 1));
      const target = targets[step] || `https://x.com/home?uc_recover=${stamp}`;
      clog("warn", `x page shell still stuck (${shell.reason}); navigating to ${target}`, "x");
      location.href = target;
      return true;
    }
    async function attemptRecoverablePageInteraction(platformId, shell) {
      if (!PAGE_RECOVERY_ENABLED.has(platformId) || !shell) return false;
      if (platformId === "x" && shell.reason === "failed_script_url") {
        const key2 = "uc_recover_click_x_failed_script_url";
        const last2 = lsNum(key2);
        if (last2 && Date.now() - last2 < 2 * 6e4) {
          if (switchXHostForRecoverableShell(shell)) return true;
        }
        lsSet(key2, String(Date.now()));
        try {
          history.replaceState(null, "", "https://x.com/home");
        } catch (e) {
        }
        clog("warn", "x failedScript URL detected; returning to clean home", "x");
        location.href = "https://x.com/home?uc_recover=" + Math.floor(Date.now() / 1e3);
        return true;
      }
      if (platformId === "x" && shell.reason === "try_again_empty_state") {
        xCaptureProfileHeaderBeforeRecovery();
        return switchXHostForRecoverableShell(shell);
      }
      const key = `uc_recover_click_${platformId}_${shell.reason || "shell"}`;
      const last = lsNum(key);
      if (platformId === "x") {
        if (last && Date.now() - last < 15e3) return false;
        lsSet(key, String(Date.now()));
        if (switchXHostForRecoverableShell(shell)) return true;
        return false;
      }
      if (last && Date.now() - last < 6e4) return false;
      const button = findRecoverablePageActionButton(platformId);
      if (!button) {
        if (platformId === "x" && switchXHostForRecoverableShell(shell)) return true;
        return false;
      }
      lsSet(key, String(Date.now()));
      try {
        button.scrollIntoView({ block: "center", inline: "center" });
      } catch (e) {
      }
      await sleep(jitter(700));
      try {
        button.click();
        clog("warn", `${platformId} page shell action clicked (${shell.reason || "recoverable"})`, platformId);
        return true;
      } catch (e) {
        return false;
      }
    }
    const CAPTURE = { stories: true, highlights: true, comments: true };
    class WallError extends Error {
    }
    async function fetchJson(url, opts) {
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
    function urlId(u) {
      let s = u || "";
      try {
        const x2 = new URL(u);
        s = x2.origin + x2.pathname;
      } catch (e) {
      }
      let h = 5381;
      for (let i = 0; i < s.length; i++) h = (h << 5) + h + s.charCodeAt(i) >>> 0;
      return h.toString(36);
    }
    function makeSink() {
      const seen = /* @__PURE__ */ new Set();
      const items = [];
      return {
        items,
        add(it) {
          if (!it || !it.url || !it.content_id) return;
          const k = it.content_id + "|" + it.url;
          if (seen.has(k)) return;
          seen.add(k);
          items.push(it);
        }
      };
    }
    function imageUrlsFromElement(im) {
      const out = [];
      const add = (u) => {
        if (u && /^https?:/i.test(u) && !out.includes(u)) out.push(u);
      };
      try {
        add(im.currentSrc);
      } catch (e) {
      }
      try {
        add(im.src);
      } catch (e) {
      }
      try {
        const srcset = im.getAttribute && im.getAttribute("srcset");
        if (srcset) {
          srcset.split(",").forEach((part) => {
            const u = part.trim().split(/\s+/)[0];
            add(u);
          });
        }
      } catch (e) {
      }
      return out;
    }
    function urlsFromCssValue(value) {
      const out = [];
      const text = String(value || "");
      const re = /url\(["']?([^"')]+)["']?\)/gi;
      let m;
      while ((m = re.exec(text)) !== null) {
        if (m[1] && /^https?:/i.test(m[1]) && !out.includes(m[1])) out.push(m[1]);
      }
      return out;
    }
    function videoUrlsFromElement(video) {
      const out = [];
      const add = (u) => {
        if (u && /^https?:/i.test(u) && !out.includes(u)) out.push(u);
      };
      try {
        add(video.currentSrc);
      } catch (e) {
      }
      try {
        add(video.src);
      } catch (e) {
      }
      try {
        video.querySelectorAll("source[src]").forEach((source) => add(source.src || source.getAttribute("src")));
      } catch (e) {
      }
      try {
        video.querySelectorAll("source[srcset]").forEach((source) => {
          String(source.getAttribute("srcset") || "").split(",").forEach((part) => {
            add(part.trim().split(/\s+/)[0]);
          });
        });
      } catch (e) {
      }
      return out;
    }
    function elementLooksTooSmall(el, min = 120) {
      try {
        const r = el.getBoundingClientRect && el.getBoundingClientRect();
        if (r && r.width && r.height && (r.width < min || r.height < min)) return true;
      } catch (e) {
      }
      return false;
    }
    function imageLooksTooSmall(im, min = 120) {
      try {
        const nw = im.naturalWidth || 0;
        const nh = im.naturalHeight || 0;
        if (nw && nh && (nw < min || nh < min)) return true;
        const r = im.getBoundingClientRect && im.getBoundingClientRect();
        if (r && r.width && r.height && (r.width < 48 || r.height < 48)) return true;
      } catch (e) {
      }
      return false;
    }
    function hasExplicitVerifiedFlag(value) {
      if (!value || typeof value !== "object") return false;
      return [
        "is_verified",
        "verified",
        "isVerified",
        "is_blue_verified",
        "isBlueVerified",
        "blue_verified",
        "blueVerified",
        "author_is_verified",
        "channel_is_verified",
        "is_verified_merchant",
        "isVerifiedMerchant",
        "verifiedMerchant",
        "verified_badge"
      ].some((key) => value[key] === true || value[key] === 1 || typeof value[key] === "string" && /^(true|1|yes)$/i.test(value[key].trim()));
    }
    function hasVisibleVerifiedBadge(root) {
      if (!root || !root.querySelectorAll) return false;
      const candidates = [root, ...root.querySelectorAll("[aria-label],[title]")];
      return candidates.some((element) => [
        element.getAttribute && element.getAttribute("aria-label"),
        element.getAttribute && element.getAttribute("title")
      ].some((label) => {
        const normalized = String(label || "").normalize("NFKC").trim().toLowerCase();
        if (/\bnot\b.{0,16}\bverified\b|\b(?:un|non)[\s-]*verified\b/.test(normalized)) return false;
        return /\bverified\b/.test(normalized);
      }));
    }
    const INTIMATE_MAX_POST_LIKES = 500;
    const INTIMATE_MAX_PROFILE_FOLLOWERS = 2500;
    function countValue(value) {
      if (typeof value === "number") return Number.isFinite(value) ? value : null;
      return compactCount(value);
    }
    function objectCount(value, keys) {
      if (!value || typeof value !== "object") return null;
      for (const key of keys) {
        const count = countValue(value[key]);
        if (count !== null) return count;
      }
      return null;
    }
    function embeddedPostExceedsEngagementLimit(value) {
      const stats = value && (value.statistics || value.stats || value.statistic) || {};
      const likes = objectCount(value, ["likeCount", "like_count", "likes_count", "diggCount", "digg_count", "likes"]) ?? objectCount(stats, ["likeCount", "like_count", "likes_count", "diggCount", "digg_count", "likes"]);
      return likes !== null && likes > INTIMATE_MAX_POST_LIKES;
    }
    function postEngagementExceedsLimit(root) {
      if (!root) return false;
      try {
        const text = (root.innerText || root.textContent || "").replace(/,/g, "");
        const match = text.match(/([\d.]+\s*[KMB]?)\s+(?:likes?|reactions?)/i) || text.match(/(?:and|liked by [^\n]+ and)\s+([\d.]+\s*[KMB]?)\s+others/i);
        return !!match && (compactCount(match[1]) || 0) > INTIMATE_MAX_POST_LIKES;
      } catch (e) {
        return false;
      }
    }
    function hasTikTokMerchantFlag(value) {
      if (!value || typeof value !== "object") return false;
      return ["is_merchant", "isMerchant", "merchant", "merchant_account", "is_business_account", "isBusinessAccount"].some((key) => value[key] === true || value[key] === 1 || typeof value[key] === "string" && /^(true|1|yes)$/i.test(value[key].trim()));
    }
    function hasVisibleTikTokMerchantTag(root) {
      try {
        return /\b(?:merchant|shop)\b/i.test(root && (root.innerText || root.textContent || ""));
      } catch (e) {
        return false;
      }
    }
    function creatorExcludedByIntimateProfile(value, platform) {
      if (!value || typeof value !== "object") return false;
      const candidates = [value, value.author, value.user, value.creator, value.profile].filter(Boolean);
      return candidates.some((creator) => {
        const followers = objectCount(creator, ["followerCount", "followers_count", "follower_count", "followers"]);
        if (followers !== null && followers > INTIMATE_MAX_PROFILE_FOLLOWERS) return true;
        return platform === "tiktok" && (hasExplicitVerifiedFlag(creator) || hasTikTokMerchantFlag(creator));
      });
    }
    function hasVerifiedCreator(value, platform) {
      if (platform !== "tiktok" && platform !== "lemon8") return false;
      if (!value || typeof value !== "object") return false;
      if ((value.uniqueId || value.unique_id || value.username || value.handle) && creatorExcludedByIntimateProfile(value, platform)) return true;
      return [value.author, value.user, value.creator, value.profile].some((creator) => creatorExcludedByIntimateProfile(creator, platform));
    }
    function deepCollectMedia(obj, sink, entity, depth = 0, platform = "") {
      if (!obj || depth > 8) return;
      if (Array.isArray(obj)) {
        for (const v of obj) deepCollectMedia(v, sink, entity, depth + 1, platform);
        return;
      }
      if (typeof obj !== "object") return;
      if (hasVerifiedCreator(obj, platform)) return;
      if ((platform === "tiktok" || platform === "lemon8") && embeddedPostExceedsEngagementLimit(obj)) return;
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
            meta: { tiktok_asset_role: "video_playaddr" }
          });
        }
      }
      const coverSources = [
        obj.cover,
        obj.originCover,
        obj.dynamicCover,
        obj.video && obj.video.cover,
        obj.video && obj.video.originCover,
        obj.video && obj.video.dynamicCover,
        obj.Video && obj.Video.cover,
        obj.Video && obj.Video.originCover,
        obj.Video && obj.Video.dynamicCover
      ];
      coverSources.forEach((cover, i) => {
        const u = typeof cover === "string" ? cover : cover && (cover.urlList && cover.urlList[0] || cover.url_list && cover.url_list[0] || cover.url || cover.imageUrl || cover.image_url);
        if (typeof u === "string" && /^https?:/.test(u)) {
          sink.add({
            content_id: String(obj.id || obj.awemeId || obj.postId || u) + "_cover_" + i,
            content_type: "photo",
            url: u,
            entity_name: entity,
            kind: "post",
            meta: { tiktok_asset_role: "cover" }
          });
        }
      });
      const imgs = obj.imagePost && obj.imagePost.images || obj.images || obj.imageList || obj.imageInfo;
      if (Array.isArray(imgs)) {
        imgs.forEach((im, i) => {
          const u = im.imageURL && (im.imageURL.urlList || [])[0] || (im.urlList || [])[0] || im.url || im.imageUrl || im.imageInfos && im.imageInfos[0] && im.imageInfos[0].url;
          if (typeof u === "string") sink.add({ content_id: String(obj.id || obj.postId || u) + "_" + i, content_type: "photo", url: u, entity_name: entity });
        });
      }
      for (const k in obj) {
        const v = obj[k];
        if (v && typeof v === "object") deepCollectMedia(v, sink, entity, depth + 1, platform);
      }
    }
    function deepCollectUsers(obj, users, depth = 0, platform = "") {
      if (!obj || depth > 8 || users.length > 800) return;
      if (Array.isArray(obj)) {
        for (const v of obj) deepCollectUsers(v, users, depth + 1, platform);
        return;
      }
      if (typeof obj !== "object") return;
      if (hasVerifiedCreator(obj, platform)) return;
      const uname = obj.uniqueId || obj.unique_id || obj.handle || obj.author && obj.author.uniqueId;
      if (typeof uname === "string" && uname && uname.length < 40) {
        users.push({
          user_id: obj.id || obj.uid || obj.userId || null,
          username: uname,
          display_name: obj.nickname || obj.nick_name || obj.name || null,
          profile_pic_url: obj.avatarThumb || obj.avatar_thumb || obj.avatarMedium || obj.avatar || null
        });
      }
      for (const k in obj) {
        const v = obj[k];
        if (v && typeof v === "object") deepCollectUsers(v, users, depth + 1, platform);
      }
    }
    function tiktokQueueDetailVisit(entries) {
      if (!entries || !entries.length) return;
      const key = "uc_tiktok_detail_visit_queue";
      let existing = [];
      try {
        existing = JSON.parse(localStorage.getItem(key) || "[]");
      } catch (e) {
        existing = [];
      }
      const byId = /* @__PURE__ */ new Map();
      for (const e of [...existing, ...entries]) {
        const entry = typeof e === "string" ? { id: e, author: null } : { id: String(e && e.id || ""), author: e && e.author || null };
        if (!entry.id) continue;
        const prev = byId.get(entry.id);
        byId.set(entry.id, { id: entry.id, author: entry.author || prev && prev.author || null });
      }
      localStorage.setItem(key, JSON.stringify([...byId.values()].slice(0, 50)));
    }
    function tiktokPopDetailVisit() {
      const key = "uc_tiktok_detail_visit_queue";
      const queue = JSON.parse(localStorage.getItem(key) || "[]");
      if (!queue.length) return null;
      const next = queue.shift();
      localStorage.setItem(key, JSON.stringify(queue));
      return next;
    }
    function tiktokShouldVisitDetail() {
      const key = "uc_tiktok_detail_visit_last";
      const last = Number(localStorage.getItem(key) || "0");
      const cooldown = 18e4;
      return Date.now() - last > cooldown;
    }
    function tiktokMarkDetailVisit() {
      localStorage.setItem("uc_tiktok_detail_visit_last", String(Date.now()));
    }
    function tiktokStructuredState(state, defaultAuthor) {
      const posts = [];
      const commentsByPost = /* @__PURE__ */ new Map();
      const seenPosts = /* @__PURE__ */ new Set();
      const seenComments = /* @__PURE__ */ new Set();
      const visit = (value, depth = 0, postId = null) => {
        if (!value || depth > 8) return;
        if (Array.isArray(value)) {
          value.forEach((item) => visit(item, depth + 1, postId));
          return;
        }
        if (typeof value !== "object") return;
        const authorObject = value.author && typeof value.author === "object" ? value.author : null;
        const id = value.id || value.awemeId || value.aweme_id;
        if (id && (value.video || value.imagePost || value.image_post) && !seenPosts.has(String(id)) && !hasVerifiedCreator(value, "tiktok") && !embeddedPostExceedsEngagementLimit(value)) {
          const author = authorObject && (authorObject.uniqueId || authorObject.unique_id) || typeof value.author === "string" && value.author || defaultAuthor;
          if (author) {
            const stats = value.stats || value.statistics || {};
            const music = value.music || {};
            const video = value.video || {};
            const cover = video.cover || video.originCover || video.dynamicCover || null;
            const coverUrl = typeof cover === "string" ? cover : cover && (cover.urlList || cover.url_list || [])[0] || null;
            const caption = value.desc || value.description || null;
            posts.push({
              platform_post_id: String(id),
              author_username: String(author),
              author_platform_id: authorObject && (authorObject.id || authorObject.uid) || null,
              caption,
              hashtags: caption ? (caption.match(/#([\w-]+)/g) || []).map((tag) => tag.slice(1)) : [],
              mentions: caption ? (caption.match(/@([\w.-]+)/g) || []).map((name) => name.slice(1)) : [],
              challenges: (value.challenges || []).map((challenge) => challenge && (challenge.title || challenge.chaName)).filter(Boolean),
              music_id: music.id || null,
              music_title: music.title || null,
              music_author: music.authorName || music.author || null,
              music_duration: music.duration || null,
              duet_enabled: !!value.duetEnabled,
              stitch_enabled: !!value.stitchEnabled,
              view_count: stats.playCount || stats.play_count || null,
              likes_count: stats.diggCount || stats.likeCount || null,
              comments_count: stats.commentCount || null,
              share_count: stats.shareCount || null,
              duration: video.duration || null,
              taken_at: value.createTime || value.create_time || null,
              video_url: video.playAddr || video.play_addr || null,
              cover_image_url: coverUrl,
              metadata: { source: "tiktok_embedded_state", page_url: location.href }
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
              platform_comment_id: String(commentId),
              author_username: commentUser.uniqueId || commentUser.unique_id || null,
              author_nickname: commentUser.nickname || null,
              author_avatar_url: commentUser.avatarThumb || commentUser.avatar_thumb || null,
              text,
              like_count: value.diggCount || value.likeCount || null,
              reply_count: value.replyCommentTotal || value.reply_count || null,
              parent_comment_id: value.parentCommentId || value.parent_comment_id || null,
              created_at: value.createTime || value.create_time || null
            };
            if (!commentsByPost.has(postId)) commentsByPost.set(postId, []);
            commentsByPost.get(postId).push(row);
            seenComments.add(String(commentId));
          }
        }
        Object.values(value).forEach((child) => {
          if (child && typeof child === "object") visit(child, depth + 1, postId);
        });
      };
      visit(state);
      return { posts, commentsByPost };
    }
    function parseEmbeddedState(ids) {
      for (const id of ids) {
        const el = document.getElementById(id);
        if (el && el.textContent) {
          try {
            return JSON.parse(el.textContent);
          } catch (e) {
          }
        }
      }
      return null;
    }
    async function fetchTikTokFollowingFeed(owner) {
      try {
        const entries = performance.getEntriesByType("resource");
        const apiEntry = entries.find((e) => e.name.includes("/api/following/item_list/"));
        if (!apiEntry) return null;
        const resp = await fetch(apiEntry.name, { credentials: "include" });
        if (!resp.ok) return null;
        const data = await resp.json();
        const itemList = data.itemList || data.items || [];
        if (!itemList.length) return null;
        const posts = [];
        const commentsByPost = /* @__PURE__ */ new Map();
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
          const coverUrl = typeof cover === "string" ? cover : cover && (cover.urlList || cover.url_list || [])[0] || null;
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
              meta: { tiktok_asset_role: "following_api_video", post_url: postUrl, author_username: String(author) }
            });
          }
          if (typeof coverUrl === "string" && /^https?:\/\//i.test(coverUrl)) {
            media.push({
              content_id: String(item.id) + "_cover_0",
              content_type: "photo",
              url: coverUrl,
              entity_name: String(author),
              kind: "post",
              meta: { tiktok_asset_role: "cover", post_url: postUrl, author_username: String(author) }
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
            metadata: { source: "tiktok_following_api", page_url: location.href }
          });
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
                created_at: c.createTime || c.create_time || null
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
    function cappedHuman(base, maxMs) {
      const ms = human(base);
      return Number.isFinite(Number(maxMs)) && Number(maxMs) > 0 ? Math.min(ms, Number(maxMs)) : ms;
    }
    async function autoScroll(times = 8, dist = 1400, pause = 1800, options = {}) {
      const maxPauseMs = options && options.maxPauseMs;
      const scrollPasses = Math.max(0, Math.min(18, Math.floor(Number(times) || 0)));
      for (let i = 0; i < scrollPasses; i++) {
        window.scrollBy(0, dist * (0.7 + Math.random() * 0.6));
        await sleep(cappedHuman(pause, maxPauseMs));
      }
    }
    const FOLLOW_SWEEP_TTL_MS = 12 * 60 * 60 * 1e3;
    function collectFollowHandlesFromDom(platform, owner) {
      const users = [];
      const seen = /* @__PURE__ */ new Set();
      const ownerLc = String(owner || "").toLowerCase();
      const reserved = /^(home|explore|search|notifications|messages|settings|i|intent|share|privacy|about|tos|login|signup)$/i;
      const patterns = platform === "threads" ? [/^\/@([A-Za-z0-9._]{1,30})\/?$/] : platform === "tiktok" ? [/^\/@([A-Za-z0-9._]{1,32})\/?$/] : [/^\/([A-Za-z0-9_]{1,20})\/?$/];
      for (const a of document.querySelectorAll("a[href]")) {
        const href = (a.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com|threads\.com|tiktok\.com)/i, "");
        let handle = "";
        for (const re of patterns) {
          const m = href.match(re);
          if (m) {
            handle = m[1];
            break;
          }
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
          profile_pic_url: img && (img.currentSrc || img.src) || null
        });
      }
      return users.slice(0, 800);
    }
    async function maybeSweepFollowGraph({ platform, owner, urls, homeUrl }) {
      owner = (owner || "").trim().replace(/^@/, "");
      if (!owner || !urls) return false;
      if (deferNavigationForForcedRecovery(platform)) return false;
      const stateKey = "uc_" + platform + "_follow_sweep_state";
      const lastKey = "uc_" + platform + "_follow_sweep_last_" + owner.toLowerCase();
      const active = (() => {
        try {
          return JSON.parse(localStorage.getItem(stateKey) || "null");
        } catch (e) {
          return null;
        }
      })();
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
          await send({ type: "users", platform, context, owner: { username: owner }, users }).catch(() => {
          });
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
    const IG_APP_ID = "936619743392459";
    const IG_GQL = {
      storyReels: "39989351314045574",
      // PolarisStoriesV3ReelPageStandaloneQuery
      profile: "29367295022924226",
      // PolarisProfilePageContentQuery
      profilePosts: "40324269663887674",
      // PolarisProfilePostsQuery
      highlightsTray: "26970053832668570",
      // PolarisProfileStoryHighlightsTrayContentQuery
      taggedPosts: "29462508743399625"
      // PolarisProfileTaggedTabContentQuery
    };
    function igRelayProviders(names) {
      const out = {};
      names.forEach((n) => {
        out["__relay_internal__pv__Polaris" + n + "relayprovider"] = false;
      });
      return out;
    }
    const SPIDER_FOLLOWS_PER_SIDE = 35;
    const IG_MAX_ITEMS = 180;
    function igStorySweepCap() {
      return lsBoundedInt("ucIgStorySweepCap", 6, 5, 8);
    }
    function igDeepProfileCap() {
      return lsBoundedInt("ucIgDeepProfileCap", 3, 2, 5);
    }
    function igRestWindowMs() {
      return lsBoundedInt("ucIgRestWindowMinutes", 10, 8, 22) * 6e4;
    }
    function igFamousFollowerCap() {
      return lsBoundedInt("ucIgFamousFollowerCap", 2500, 500, 2500);
    }
    function igRevisitHourlyCap() {
      return lsBoundedInt("ucIgRevisitHourlyCap", 11, 0, 11);
    }
    function igTargetBudget() {
      const cap = igDeepProfileCap();
      return Math.max(2, Math.min(cap, 2 + (Math.random() * Math.max(1, cap - 1) | 0)));
    }
    function consumeInstagramRevisitBudget() {
      const cap = igRevisitHourlyCap();
      if (cap <= 0) return false;
      const key = "ucIgRevisitHourlyBudget";
      const bucket = Math.floor(Date.now() / 36e5);
      let state = null;
      try {
        state = JSON.parse(localStorage.getItem(key) || "null");
      } catch (e) {
      }
      if (!state || state.bucket !== bucket) state = { bucket, count: 0 };
      if (state.count >= cap) return false;
      state.count += 1;
      lsSet(key, JSON.stringify(state));
      return true;
    }
    function hasInstagramRevisitBudget() {
      const cap = igRevisitHourlyCap();
      if (cap <= 0) return false;
      const key = "ucIgRevisitHourlyBudget";
      const bucket = Math.floor(Date.now() / 36e5);
      try {
        const state = JSON.parse(localStorage.getItem(key) || "null");
        return !state || state.bucket !== bucket || Number(state.count || 0) < cap;
      } catch (e) {
        return true;
      }
    }
    const IG_SEEDED_ACCOUNTS = /* @__PURE__ */ new Set();
    const instagram = {
      id: "instagram",
      host: "www.instagram.com",
      label: "Instagram",
      csrf() {
        const m = document.cookie.match(/csrftoken=([^;]+)/);
        return m ? m[1] : "";
      },
      headers() {
        return { "x-ig-app-id": IG_APP_ID, "x-csrftoken": this.csrf(), "x-requested-with": "XMLHttpRequest" };
      },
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
          doc_id: docId,
          variables: JSON.stringify(variables),
          fb_dtsg: dtsg,
          lsd,
          fb_api_caller_class: "RelayModern",
          fb_api_req_friendly_name: friendlyName,
          server_timestamps: "true"
        });
        const res = await fetch("https://www.instagram.com/api/graphql", {
          method: "POST",
          credentials: "include",
          body,
          headers: { ...this.headers(), "content-type": "application/x-www-form-urlencoded", "x-fb-lsd": lsd, "x-fb-friendly-name": friendlyName }
        });
        if (res.status === 429 || res.status === 401 || res.status === 403) throw new WallError("HTTP " + res.status);
        if (!res.ok) {
          const err = new Error("HTTP " + res.status);
          err.status = res.status;
          throw err;
        }
        const text = (await res.text()).replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
        if (/^\s*</.test(text)) throw new WallError("login/throttle wall");
        let j;
        try {
          j = JSON.parse(text);
        } catch (e) {
          throw new Error("ig graphql " + friendlyName + ": unparseable response");
        }
        if (!j || !j.data) throw new Error("ig graphql " + friendlyName + ": " + JSON.stringify(j && j.errors || j).slice(0, 120));
        return j.data;
      },
      // Same shape as the REST reels_media response ({reels: {<reel id>: reel}}).
      async reelsMedia(reelIds, isHighlight = false) {
        try {
          const d = await this.gql(IG_GQL.storyReels, "PolarisStoriesV3ReelPageStandaloneQuery", {
            reel_ids_arr: reelIds.map(String),
            media_id: null,
            is_highlight: isHighlight,
            ...igRelayProviders(["CommunityNoteStoriesLabelEnabled"])
          });
          const list = d.xdt_api__v1__feed__reels_media && d.xdt_api__v1__feed__reels_media.reels_media || [];
          const reels = {};
          list.forEach((r) => {
            if (r && r.id != null) reels[String(r.id)] = r;
          });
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
          username,
          ...after ? { after, first: 12 } : {},
          ...igRelayProviders(["ProductTagIndicatorEnabled", "MultiCaptionCarouselEnabled", "ShortDramaEnabled", "SEOIsCrawler", "ThreadsStyleCommentsEnabled", "ReelsRecoDebugOverlayEnabled"])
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
        await hsleep(2e3);
        const d = await this.gql(IG_GQL.profile, "PolarisProfilePageContentQuery", {
          id: pk,
          enable_integrity_filters: true,
          ...igRelayProviders(["CannesGuardianExperienceEnabled", "CASB976ProfileEnabled", "ProfileInformTreatmentBannerEnabled", "WebSchoolsEnabled", "ProfileRingsGradientEnabled", "DSA16EntrypointEnabled", "RepostsConsumptionEnabled", "ShortDramaEnabled"])
        });
        const u = d && d.user;
        if (!u || !u.username) return null;
        const user = {
          ...u,
          id: String(u.pk || u.id || pk),
          _gql: true,
          edge_followed_by: { count: u.follower_count ?? null },
          edge_follow: { count: u.following_count ?? null },
          profile_pic_url_hd: u.hd_profile_pic_url_info && u.hd_profile_pic_url_info.url || u.profile_pic_url,
          edge_owner_to_timeline_media: { count: u.media_count ?? null, edges: [], page_info: { has_next_page: false } }
        };
        if (u.is_verified !== true && !(u.is_private && !(u.friendship_status && u.friendship_status.following))) {
          try {
            await hsleep(2e3);
            const c = await this._profilePostsPage(u.username);
            if (c) user.edge_owner_to_timeline_media = { count: u.media_count ?? null, edges: c.edges || [], page_info: c.page_info || {} };
          } catch (e) {
            if (e instanceof WallError) throw e;
          }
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
            const viaGql = await this._getProfileGql(username).catch((err) => {
              if (err instanceof WallError) throw err;
              return null;
            });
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
          user_id: user.id,
          username: user.username,
          full_name: user.full_name,
          bio: user.biography,
          followers_count: user.edge_followed_by && user.edge_followed_by.count,
          following_count: user.edge_follow && user.edge_follow.count,
          posts_count: user.edge_owner_to_timeline_media && user.edge_owner_to_timeline_media.count,
          is_verified: user.is_verified,
          is_private: user.is_private,
          profile_pic_url: user.profile_pic_url_hd || user.profile_pic_url,
          external_url: user.external_url
        } }).catch(() => {
        });
      },
      // Pull caption + engagement off a post node — these are ALREADY in the
      // web_profile_info / feed/user response, so capturing them costs no extra
      // requests. Handles both the GraphQL (edge_*) and v1 (caption/like_count) shapes.
      postMeta(n) {
        const caption = n.edge_media_to_caption && n.edge_media_to_caption.edges && n.edge_media_to_caption.edges[0] && n.edge_media_to_caption.edges[0].node.text || n.caption && (n.caption.text || (typeof n.caption === "string" ? n.caption : null)) || null;
        const likes = (n.edge_liked_by && n.edge_liked_by.count) ?? (n.edge_media_preview_like && n.edge_media_preview_like.count) ?? n.like_count ?? null;
        const comments = (n.edge_media_to_comment && n.edge_media_to_comment.count) ?? (n.edge_media_to_parent_comment && n.edge_media_to_parent_comment.count) ?? n.comment_count ?? null;
        const views = n.video_view_count ?? n.view_count ?? n.play_count ?? null;
        return {
          caption,
          likes_count: likes,
          comments_count: comments,
          views_count: views,
          taken_at: n.taken_at_timestamp || n.taken_at || null,
          shortcode: n.shortcode || n.code || null,
          location: n.location && (n.location.name || n.location.short_name) || null,
          location_lat: (n.location && (n.location.lat ?? n.location.latitude)) ?? null,
          location_lng: (n.location && (n.location.lng ?? n.location.longitude)) ?? null,
          music_title: n.clips_music_attribution_info && n.clips_music_attribution_info.song_name || n.music_metadata && n.music_metadata.music_info && n.music_metadata.music_info.music_asset_info && n.music_metadata.music_info.music_asset_info.title || null,
          music_author: n.clips_music_attribution_info && n.clips_music_attribution_info.artist_name || n.music_metadata && n.music_metadata.music_info && n.music_metadata.music_info.music_asset_info && n.music_metadata.music_info.music_asset_info.display_artist || null
        };
      },
      extractMedia(node, username) {
        const out = [];
        const meta = this.postMeta(node);
        if (meta.likes_count !== null && meta.likes_count > INTIMATE_MAX_POST_LIKES) return out;
        const push = (n, cid2) => {
          let url = null, type = "photo";
          if (n.video_url) {
            url = n.video_url;
            type = "video";
          } else if (n.video_versions && n.video_versions[0]) {
            url = n.video_versions[0].url;
            type = "video";
          } else if (n.display_url) {
            url = n.display_url;
          } else if (n.image_versions2 && n.image_versions2.candidates && n.image_versions2.candidates[0]) {
            url = n.image_versions2.candidates[0].url;
          }
          if (url) out.push({ content_id: String(cid2), content_type: type, url, entity_name: username, meta });
        };
        const cid = node.id || node.pk || node.code;
        const children = node.edge_sidecar_to_children && node.edge_sidecar_to_children.edges || node.carousel_media;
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
          media_type: n.is_video || n.video_versions ? "video" : n.carousel_media || n.edge_sidecar_to_children ? "carousel" : "photo",
          caption: m.caption,
          hashtags: (cap.match(/#[\w.]+/g) || []).map((s) => s.slice(1)),
          mentions: (cap.match(/@[\w.]+/g) || []).map((s) => s.slice(1)),
          location: m.location,
          location_lat: m.location_lat,
          location_lng: m.location_lng,
          music_title: m.music_title,
          music_author: m.music_author,
          likes_count: m.likes_count,
          comments_count: m.comments_count,
          taken_at: m.taken_at,
          video_duration: n.video_duration || null,
          metadata: { views_count: m.views_count, shortcode: m.shortcode }
        };
      },
      async scrapeUserMedia(user, username, maxItems = IG_MAX_ITEMS) {
        const media = [], posts = [];
        const tl = user.edge_owner_to_timeline_media;
        if (tl && tl.edges) tl.edges.forEach((e) => {
          media.push(...this.extractMedia(e.node, username));
          const post = this.buildPost(e.node);
          if (post) posts.push(post);
        });
        let maxId = tl && tl.page_info && tl.page_info.end_cursor;
        let hasNext = tl && tl.page_info && tl.page_info.has_next_page;
        while (hasNext && media.length < maxItems) {
          await hsleep(4e3);
          if (user._gql) {
            const c = await this._profilePostsPage(username, maxId);
            if (!c) break;
            (c.edges || []).forEach((e) => {
              media.push(...this.extractMedia(e.node, username));
              const post = this.buildPost(e.node);
              if (post) posts.push(post);
            });
            maxId = c.page_info && c.page_info.end_cursor;
            hasNext = !!(c.page_info && c.page_info.has_next_page && maxId);
            continue;
          }
          const url = "https://www.instagram.com/api/v1/feed/user/" + user.id + "/?count=33" + (maxId ? "&max_id=" + maxId : "");
          const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
          (j.items || []).forEach((it) => {
            media.push(...this.extractMedia(it, username));
            const post = this.buildPost(it);
            if (post) posts.push(post);
          });
          maxId = j.next_max_id;
          hasNext = j.more_available && !!maxId;
        }
        return { media, posts };
      },
      // ---- stories / highlights / comments (opt-in; extra requests) ----------
      storyItemMedia(it, username, kind) {
        let url = null, type = "photo";
        if (it.video_versions && it.video_versions[0]) {
          url = it.video_versions[0].url;
          type = "video";
        } else if (it.image_versions2 && it.image_versions2.candidates && it.image_versions2.candidates[0]) {
          url = it.image_versions2.candidates[0].url;
        }
        const cid = it.pk || it.id;
        const taken_at = it.taken_at || it.device_timestamp || null;
        return url ? [{ content_id: String(cid), content_type: type, url, entity_name: username, kind, taken_at }] : [];
      },
      _reelItems(j, key) {
        const reel = j.reels && j.reels[key] || j.reels_media && j.reels_media[0] || null;
        return reel && reel.items || [];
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
        entries.forEach((t) => {
          nameById[String(t.user.pk)] = t.user.username || String(t.user.pk);
        });
        let saved = 0;
        for (let i = 0; i < ids.length; i += 20) {
          const chunk = ids.slice(i, i + 20);
          let j;
          try {
            j = await this.reelsMedia(chunk);
          } catch (e) {
            if (e instanceof WallError) throw e;
            continue;
          }
          for (const id of chunk) {
            const media = [];
            this._reelItems(j, id).forEach((it) => media.push(...this.storyItemMedia(it, nameById[id], "story")));
            if (media.length) {
              await send({ type: "ingest", platform: "instagram", username: nameById[id], items: media });
              saved += media.length;
            }
          }
          await hsleep(4e3);
        }
        if (saved) clog("info", `story tray: +${saved} story media across ${ids.length} account(s)`, "instagram");
        return saved;
      },
      async getHighlights(userId, username, maxReels = 5) {
        let reels;
        try {
          const d = await this.gql(IG_GQL.highlightsTray, "PolarisProfileStoryHighlightsTrayContentQuery", { user_id: String(userId), first: maxReels, max_highlights_to_fetch_on_pagination: maxReels });
          reels = (d.highlights && d.highlights.edges || []).map((e) => e && e.node).filter((n) => n && n.id);
        } catch (e) {
          if (e instanceof WallError) throw e;
          const tray = await fetchJson("https://www.instagram.com/api/v1/highlights/" + userId + "/highlights_tray/", { headers: this.headers(), credentials: "include" });
          reels = tray.tray || [];
        }
        reels = reels.slice(0, maxReels);
        const media = [];
        for (const r of reels) {
          await hsleep(4e3);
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
          text: c.text,
          like_count: c.comment_like_count,
          created_at: c.created_at,
          is_reply: false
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
          return taggedUserId && uid === taggedUserId || taggedUsername && uname.toLowerCase() === taggedUsername.toLowerCase();
        };
        const addTaggedIn = (it) => {
          if (taggedUserId && it.user && it.user.pk != null && String(it.user.pk) === taggedUserId) return;
          const platformPostId = it.id || it.pk || it.code || null;
          const shortcode = it.shortcode || it.code || null;
          const sourceUrl = shortcode ? `https://www.instagram.com/p/${shortcode}/` : it.permalink || null;
          const tags = it.usertags && it.usertags.in || [];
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
              source_url: sourceUrl
            });
          }
        };
        const take = (it) => {
          if (!it || it.user && it.user.is_verified === true) return;
          this.extractMedia(it, username).forEach((m) => media.push({ ...m, kind: "tagged" }));
          addTaggedIn(it);
          if (it.user) users.push({ user_id: it.user.pk, username: it.user.username, display_name: it.user.full_name });
          const tags = it.usertags && it.usertags.in || [];
          tags.forEach((t) => {
            if (t.user && t.user.is_verified !== true) users.push({ user_id: t.user.pk, username: t.user.username, display_name: t.user.full_name });
          });
        };
        try {
          let after = null;
          for (let page = 0; page < 3; page++) {
            const d = await this.gql(IG_GQL.taggedPosts, "PolarisProfileTaggedTabContentQuery", {
              user_id: String(userId),
              count: 12,
              ...after ? { after, first: 12 } : {},
              ...igRelayProviders(["ShortDramaEnabled", "SEOIsCrawler"])
            });
            const c = d.xdt_api__v1__usertags__user_id__feed_connection;
            if (!c) break;
            (c.edges || []).forEach((e) => take(e && e.node));
            after = c.page_info && c.page_info.has_next_page ? c.page_info.end_cursor : null;
            if (!after) break;
            await hsleep(4e3);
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
            const tags = it.usertags && it.usertags.in || [];
            tags.forEach((t) => {
              if (t.user && t.user.is_verified !== true) users.push({ user_id: t.user.pk, username: t.user.username, display_name: t.user.full_name });
            });
          });
          maxId = j.next_max_id;
          if (!maxId || !j.more_available) break;
          await hsleep(4e3);
        }
        return { media, users, tagged_in };
      },
      async getFollows(userId, kind, max) {
        const out = [];
        let maxId = "";
        while (out.length < max) {
          const url = "https://www.instagram.com/api/v1/friendships/" + userId + "/" + kind + "/?count=50" + (maxId ? "&max_id=" + maxId : "");
          const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
          (j.users || []).forEach((u) => {
            if (u && u.username && u.is_verified !== true) out.push({ username: u.username });
          });
          maxId = j.next_max_id;
          if (!maxId) break;
          await hsleep(4e3);
        }
        return out.slice(0, max);
      },
      // EXPIRING content (24h stories + highlights) — grab these FIRST each cycle.
      async _expiring(user, username) {
        let saved = 0;
        if (!user.id || user.is_verified === true) return 0;
        await hsleep(3500);
        try {
          const s = await this.getStories(user.id, username);
          if (s.length) {
            await send({ type: "ingest", platform: "instagram", username, items: s });
            saved += s.length;
            clog("info", `${username}: +${s.length} story media (expiring)`, "instagram");
          }
        } catch (e) {
          if (e instanceof WallError) throw e;
        }
        await hsleep(3500);
        try {
          const h = await this.getHighlights(user.id, username);
          if (h.length) {
            await send({ type: "ingest", platform: "instagram", username, items: h });
            saved += h.length;
            clog("info", `${username}: +${h.length} highlight media`, "instagram");
          }
        } catch (e) {
          if (e instanceof WallError) throw e;
        }
        return saved;
      },
      // DEEP scrape — timeline media + post metadata + comments + tagged + follow-graph.
      async _deep(user, username, hop) {
        let saved = 0, discovered = 0;
        if (user.is_verified === true) return { saved, discovered };
        const { media, posts } = await this.scrapeUserMedia(user, username);
        if (media.length) {
          await send({ type: "ingest", platform: "instagram", username, items: media });
          saved += media.length;
        }
        if (posts.length) {
          await send({ type: "posts", platform: "instagram", username, posts });
        }
        for (const p of posts.slice(0, 3)) {
          await hsleep(6e3);
          try {
            const cm = await this.getComments(p.platform_post_id);
            if (cm.length) await send({ type: "comments", platform: "instagram", post_id: p.platform_post_id, comments: cm });
          } catch (e) {
            if (e instanceof WallError) throw e;
          }
        }
        if (user.id) {
          await hsleep(5e3);
          try {
            const tg = await this.getTagged(user.id, username);
            if (tg.media.length) {
              await send({ type: "ingest", platform: "instagram", username, items: tg.media });
              saved += tg.media.length;
              clog("info", `${username}: +${tg.media.length} tagged media`, "instagram");
            }
            if (tg.users.length) await send({ type: "users", platform: "instagram", context: "tagged", users: tg.users });
            if (tg.tagged_in && tg.tagged_in.length) {
              await send({ type: "tagged_in", platform: "instagram", username, tagged_in: tg.tagged_in });
              clog("info", `${username}: +${tg.tagged_in.length} tagged_in relationship(s)`, "instagram");
            }
          } catch (e) {
            if (e instanceof WallError) throw e;
          }
        }
        if (hop < 2 && user.id && Math.random() < 0.3) {
          await hsleep(5e3);
          const a = await this.getFollows(user.id, "followers", SPIDER_FOLLOWS_PER_SIDE);
          const b = await this.getFollows(user.id, "following", SPIDER_FOLLOWS_PER_SIDE);
          const found = a.concat(b);
          if (found.length) {
            await send({ type: "discover", platform: "instagram", source: username, hop, discovered: found });
            discovered += found.length;
          }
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
        let ownerUsername = null;
        try {
          ownerUsername = window._sharedData && window._sharedData.config && window._sharedData.config.viewer && window._sharedData.config.viewer.username || null;
        } catch (e) {
        }
        const owner = { id: myId, username: ownerUsername };
        let followers = [], following = [];
        try {
          followers = await this.getFollows(myId, "followers", 200);
          following = await this.getFollows(myId, "following", 200);
        } catch (e) {
          return;
        }
        if (followers.length) await send({ type: "users", platform: "instagram", context: "follower", owner, users: followers }).catch(() => {
        });
        if (following.length) await send({ type: "users", platform: "instagram", context: "follow", owner, users: following }).catch(() => {
        });
        const users = followers.concat(following);
        if (users.length) {
          await send({ type: "seed", platform: "instagram", users }).catch(() => {
          });
          clog("info", `self-seed [${ownerUsername || myId}]: ${followers.length} followers + ${following.length} following recorded + seeded`, "instagram");
        }
      },
      async runCycle() {
        if (/^\/direct(?:\/|$)/.test(location.pathname || "")) {
          return { targets: 0, saved: 0, discovered: 0, dm_tab: true };
        }
        const igOwner = instagramLoggedInOwner();
        const igYieldKey = "uc_ig_revisit_yield";
        const igYieldTurn = localStorage.getItem(igYieldKey) === "1";
        const mediaRevisit = await maybeStartBrowserMediaRevisit("instagram", igOwner, { allowNew: !igYieldTurn });
        if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, discovered: 0 };
        if (mediaRevisit && mediaRevisit.content_id) {
          const result = await finishInstagramBrowserMediaRevisit(mediaRevisit, igOwner);
          try {
            localStorage.setItem(igYieldKey, "1");
          } catch (e) {
          }
          return { targets: 1, saved: result.observed, discovered: 0, media_revisit: true };
        }
        try {
          localStorage.removeItem(igYieldKey);
        } catch (e) {
        }
        try {
          const cd = await send({ type: "igCooldown", account: igOwner });
          if (cd && cd.cooling && cd.secs_left > 0) {
            setWall("instagram", Math.ceil(cd.secs_left / 60), igOwner);
            const who = cd.account ? ` for ${cd.account}` : "";
            clog("warn", `IG: headless in 429 cooldown${who} (streak ${cd.streak}, ${Math.ceil(cd.secs_left / 60)}m) \u2014 extension resting in sync`, "instagram");
          }
        } catch (e) {
        }
        const left = wallLeftMs("instagram", igOwner);
        if (left > 0) {
          clog("warn", `IG throttled \u2014 resting, ${Math.ceil(left / 6e4)}m left (not touching IG)`, "instagram");
          await sleep(Math.min(left, human(igRestWindowMs())));
          return { targets: 0, saved: 0, discovered: 0, walled: true };
        }
        const _dsm = document.cookie.match(/ds_user_id=(\d+)/);
        const _curId = _dsm ? _dsm[1] : null;
        if (_curId && !IG_SEEDED_ACCOUNTS.has(_curId)) {
          IG_SEEDED_ACCOUNTS.add(_curId);
          this.seedFromSelf();
        }
        const forcedRecovery = forcedRecoveryMode("instagram");
        let saved = 0, discovered = 0, visited = 0;
        const isFeed = /^\/(?:(?:home|feed)\/?)?$/.test(location.pathname || "");
        if (isFeed) {
          clog("info", "Instagram resident home feed cycle \u2014 auto-scrolling", "instagram");
          await reportBrowserRecoveryProbe("instagram", "feed", { mode: "feed" });
          await autoScroll(forcedRecovery ? 3 : 7, 1400, forcedRecovery ? 900 : 1800, {
            maxPauseMs: forcedRecovery ? 1500 : 3e3
          });
          const sink = harvestDom("feed", {
            imgRe: /(cdninstagram\.com|fbcdn\.net)/i,
            junkRe: /profile_pic|rsrc\.php|s150x150|s320x320|emoji|sprite|static/i,
            platform: "instagram"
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
              probe_meta: { posts: posts.length, authors: authors.length }
            }, { timeoutMs: 45e3 });
            saved += sink.items.length;
          }
          if (posts.length) {
            sendSideEffect(
              { type: "posts", platform: "instagram", username: "feed", posts },
              "instagram",
              "Instagram feed post write",
              { timeoutMs: 25e3 }
            );
          }
          if (authors.length) {
            sendSideEffect(
              { type: "users", platform: "instagram", context: "seen", users: authors },
              "instagram",
              "Instagram seen-user write",
              { timeoutMs: 25e3 }
            );
          }
        }
        let resp = [];
        try {
          resp = await send({ type: "getTargets", platform: "instagram" }) || [];
        } catch (e) {
        }
        const pool = (Array.isArray(resp) ? resp : []).map((t) => typeof t === "string" ? { username: t, hop: 0 } : t).filter((t) => t && t.username).sort((a, b) => Number(b.is_private === true || b.is_private === "true" || b.metadata && b.metadata.is_private === true || b.metadata && b.metadata.is_private === "true") - Number(a.is_private === true || a.is_private === "true" || a.metadata && a.metadata.is_private === true || a.metadata && a.metadata.is_private === "true"));
        if (!pool.length) return { targets: isFeed ? 1 : 0, saved, discovered: 0 };
        const cache = /* @__PURE__ */ new Map();
        const getUser = async (u) => {
          if (cache.has(u)) return cache.get(u);
          const p = await this.getProfile(u);
          cache.set(u, p);
          return p;
        };
        const okProfile = (user) => user && user.is_verified !== true && user.is_business_account !== true && user.is_professional_account !== true && (user.edge_followed_by && user.edge_followed_by.count || 0) <= igFamousFollowerCap();
        try {
          saved += await this.getStoryTray();
        } catch (e) {
          if (e instanceof WallError) {
            const mins = await applyThrottleWall("instagram", "story-tray");
            clog("warn", `throttled in story-tray \u2014 backing off ${mins}m`, "instagram");
            return { targets: visited, saved, discovered, walled: true };
          }
          clog("warn", `story-tray sweep failed: ${e.message}`, "instagram");
        }
        await hsleep(6e3);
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
              clog("warn", `throttled in sweep \u2014 backing off ${mins}m (persisted, survives refresh)`, "instagram");
              return { targets: visited, saved, discovered, walled: true };
            }
            clog("warn", `sweep failed ${t.username}: ${e.message}`, "instagram");
          }
          await hsleep(9e3);
        }
        const taggedDoneList = await fbWalkGet("uc_ig_tagged_backfill_done", []) || [];
        const taggedDone = new Set(taggedDoneList.map((u) => String(u).toLowerCase()));
        const deep = shuffle(pool.slice()).slice(0, igTargetBudget());
        clog("info", `deep scrape: ${deep.length} profile(s)`, "instagram");
        for (const t of deep) {
          const hop = typeof t.hop === "number" ? t.hop : 0;
          try {
            const user = await getUser(t.username);
            visited++;
            if (!user) continue;
            if (user.is_verified === true) {
              clog("info", `skip verified ${t.username}`, "instagram");
              continue;
            }
            if (!okProfile(user)) {
              clog("info", `skip famous ${t.username}`, "instagram");
              continue;
            }
            await this._sendProfile(user);
            const r = await this._deep(user, t.username, hop);
            saved += r.saved;
            discovered += r.discovered;
            taggedDone.add(String(t.username).toLowerCase());
          } catch (e) {
            if (e instanceof WallError) {
              const mins = await applyThrottleWall("instagram", "deep-profile");
              clog("warn", `throttled at ${t.username} \u2014 backing off ${mins}m (persisted)`, "instagram");
              break;
            }
            clog("warn", `scrape failed ${t.username}: ${e.message}`, "instagram");
          }
          await hsleep(22e3);
        }
        try {
          const pending = pool.filter((t) => !taggedDone.has(String(t.username).toLowerCase())).slice(0, 3);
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
                await fbWalkSet("uc_ig_tagged_backfill_done", [...taggedDone].slice(-5e3));
                const mins = await applyThrottleWall("instagram", "tagged-backfill");
                clog("warn", `throttled in tagged-backfill \u2014 backing off ${mins}m (persisted)`, "instagram");
                return { targets: visited, saved, discovered, walled: true };
              }
              clog("warn", `tagged backfill failed ${t.username}: ${e.message}`, "instagram");
            }
            await hsleep(15e3);
          }
          await fbWalkSet("uc_ig_tagged_backfill_done", [...taggedDone].slice(-5e3));
        } catch (e) {
          if (e instanceof WallError) throw e;
          clog("warn", `tagged backfill sweep failed: ${e.message}`, "instagram");
        }
        return { targets: visited, saved, discovered };
      }
    };
    async function finishInstagramBrowserMediaRevisit(activeMediaRevisit, igOwner) {
      const username = activeMediaRevisit.username || igOwner || "instagram";
      await reportBrowserRecoveryProbe("instagram", username, {
        mode: "detail_revisit",
        revisit_content_id: activeMediaRevisit.content_id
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
        probe_meta: { revisit_content_id: activeMediaRevisit.content_id }
      }, { timeoutMs: 45e3 });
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
    async function sendInstagramPageComments() {
      try {
        if (!/^\/(?:p|reel|reels|tv)\//i.test(location.pathname || "")) return 0;
        const texts = Array.from(document.querySelectorAll('script[type="application/json"]')).map((el) => el.textContent || "").filter((t) => t.includes("comments_connection"));
        let sent = 0;
        for (const batch of igCommentsFromJsonTexts(texts)) {
          await send({ type: "comments", platform: "instagram", post_id: batch.post_id, comments: batch.comments, collection_surface: "detail_page" }, { timeoutMs: 2e4 });
          sent += batch.comments.length;
        }
        if (sent) clog("info", `instagram \xB7 +${sent} comment(s) from post page`, "instagram");
        return sent;
      } catch (e) {
        clog("warn", `Instagram post-page comments skipped: ${e && e.message ? e.message : e}`, "instagram");
        return 0;
      }
    }
    function collectIgEmbeddedPostMedia(sink, username, activeMediaRevisit) {
      try {
        const shortcode = (location.pathname.match(/^\/(?:p|reel|reels|tv)\/([^/?#]+)/i) || [])[1] || "";
        const targetPk = activeMediaRevisit && activeMediaRevisit.content_id ? String(activeMediaRevisit.content_id).split("_")[0] : "";
        if (!shortcode && !targetPk) return;
        const seen = typeof WeakSet !== "undefined" ? /* @__PURE__ */ new WeakSet() : null;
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
          const code = typeof node.code === "string" ? node.code : typeof node.shortcode === "string" ? node.shortcode : "";
          const matchesPost = shortcode && code === shortcode || targetPk && pk === targetPk;
          if (matchesPost && (node.carousel_media || node.edge_sidecar_to_children || node.video_versions || node.video_url || node.image_versions2 || node.display_url)) {
            const userObj = node.user || node.owner || {};
            if (userObj && userObj.is_verified === true) return;
            const postAuthor = userObj && userObj.username || username || "instagram";
            instagram.extractMedia(node, postAuthor).forEach((item) => {
              sink.add({
                ...item,
                meta: {
                  ...item.meta || {},
                  post_url: location.href,
                  ig_asset_role: "embedded_script_json"
                }
              });
            });
          }
          for (const v of Object.values(node)) {
            if (v && typeof v === "object") visit(v, depth + 1);
          }
        };
        for (const s of document.querySelectorAll('script[type="application/json"]')) {
          const txt = s.textContent || "";
          if (!txt || !txt.includes("carousel_media") && !txt.includes("video_versions") && !txt.includes("image_versions2")) continue;
          if (shortcode && !txt.includes(shortcode) && targetPk && !txt.includes(targetPk)) continue;
          try {
            visit(JSON.parse(txt), 0);
          } catch (_) {
          }
        }
      } catch (_) {
      }
    }
    function collectIgDetailDomMedia(sink, username, activeMediaRevisit = null) {
      collectIgEmbeddedPostMedia(sink, username, activeMediaRevisit);
      if (sink.items.length > 0) return;
      harvestDom(username || "instagram", {
        imgRe: /(cdninstagram\.com|fbcdn\.net)/i,
        junkRe: /profile|s\d+x\d+|emoji|sprite|static/i,
        platform: "instagram"
      }).items.forEach((item) => sink.add(item));
    }
    function tiktokRevisitKey() {
      return "uc_tiktok_revisit_active";
    }
    async function browserRevisitTabId() {
      const response = await send({ type: "getBrowserTabId" }, { retries: 0, timeoutMs: 5e3 }).catch(() => null);
      if (!response || response.tab_id == null) return null;
      const tabId = response && Number(response.tab_id);
      return Number.isInteger(tabId) && tabId >= 0 ? tabId : null;
    }
    async function browserRevisitTabState(tabId, platform, url) {
      const id = Number(tabId);
      if (!Number.isInteger(id) || id < 0) return null;
      const response = await send({
        type: "getBrowserRevisitTabState",
        tab_id: id,
        platform,
        url
      }, { retries: 0, timeoutMs: 5e3 }).catch(() => null);
      return response && response.ok ? response : null;
    }
    function browserMediaRevisitPageMatches(platform, actualUrl, targetUrl) {
      try {
        const actual = new URL(actualUrl);
        const target = new URL(targetUrl);
        if (actual.pathname.replace(/\/$/, "") !== target.pathname.replace(/\/$/, "")) return false;
        const hosts = {
          instagram: /* @__PURE__ */ new Set(["instagram.com", "www.instagram.com"]),
          threads: /* @__PURE__ */ new Set(["threads.com", "www.threads.com", "threads.net", "www.threads.net"]),
          tiktok: /* @__PURE__ */ new Set(["tiktok.com", "www.tiktok.com"]),
          x: /* @__PURE__ */ new Set(["x.com", "www.x.com", "twitter.com", "www.twitter.com"]),
          facebook: /* @__PURE__ */ new Set(["facebook.com", "www.facebook.com", "m.facebook.com"]),
          lemon8: /* @__PURE__ */ new Set(["lemon8-app.com", "www.lemon8-app.com", "lemon8.com", "www.lemon8.com"])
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
    const BROWSER_REVISIT_RESULT_TIMEOUT_MS = 10 * 60 * 1e3;
    async function armBrowserRevisitWatchdog(queue, platform, active) {
      if (!active || !active.content_id) return;
      await send({
        type: "browserRevisitNavigationStarted",
        queue,
        platform,
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        url: active.url || active.post_url || null,
        navigation_started_at: active.navigation_started_at || active.claimed_at || Date.now()
      }, { retries: 1, timeoutMs: 8e3 }).catch(() => null);
    }
    function currentTikTokRevisit() {
      try {
        const active = JSON.parse(localStorage.getItem(tiktokRevisitKey()) || "null");
        if (!active || !active.content_id) return null;
        return active;
      } catch (e) {
        localStorage.removeItem(tiktokRevisitKey());
        return null;
      }
    }
    async function sendTikTokRevisitResult(active, result) {
      if (!active || !active.content_id) return false;
      const payload = result || active.result_pending || {
        type: "tiktokRevisitResult",
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status: "failed",
        reason: "detail_result_missing",
        username: active.username || null
      };
      const response = await send(payload, { retries: 2, timeoutMs: 12e3 }).catch(() => null);
      if (response && response.ok) {
        localStorage.removeItem(tiktokRevisitKey());
        return true;
      }
      localStorage.setItem(tiktokRevisitKey(), JSON.stringify({ ...active, result_pending: payload }));
      return false;
    }
    async function maybeStartTikTokRevisit(owner) {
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
            username: active.username || owner || null
          });
          return { ...active, navigating: true };
        }
        const tabId2 = await browserRevisitTabId();
        if (tabId2 === null) return { ...active, navigating: true };
        if (active.tab_id != null && Number(active.tab_id) !== tabId2) {
          const owner2 = await browserRevisitTabState(active.tab_id, "tiktok", activeUrl);
          const heartbeat = Number(active.owner_heartbeat_at || active.navigation_started_at || active.claimed_at || 0);
          const age = Date.now() - heartbeat;
          const ownerAtTarget = Boolean(owner2 && owner2.exists && owner2.at_target);
          const timeout = owner2 ? ownerAtTarget ? BROWSER_REVISIT_RESULT_TIMEOUT_MS : BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS : BROWSER_REVISIT_RESULT_TIMEOUT_MS;
          const reason = owner2 && owner2.exists === false ? "detail_tab_closed" : age > timeout ? owner2 ? ownerAtTarget ? "detail_result_timeout" : "detail_navigation_timeout" : "detail_tab_owner_unresponsive" : null;
          if (reason) {
            await sendTikTokRevisitResult(active, {
              type: "tiktokRevisitResult",
              content_id: active.content_id,
              claim_attempt: active.attempts ?? null,
              status: "failed",
              reason,
              username: active.username || null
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
              username: active.username || owner || null
            });
            return { ...active, navigating: true };
          }
          active.tab_id = tabId2;
        }
        active.owner_heartbeat_at = Date.now();
        localStorage.setItem(tiktokRevisitKey(), JSON.stringify(active));
        await armBrowserRevisitWatchdog("tiktok", "tiktok", active);
        if (!browserMediaRevisitPageMatches("tiktok", location.href, activeUrl) && Date.now() - Number(active.navigation_started_at || active.claimed_at || Date.now()) > BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS) {
          await sendTikTokRevisitResult(active, {
            type: "tiktokRevisitResult",
            content_id: active.content_id,
            claim_attempt: active.attempts ?? null,
            status: "failed",
            reason: "detail_navigation_timeout",
            username: active.username || owner || null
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
          username: target.username || null
        });
        return { ...target, navigating: true };
      }
      const now = Date.now();
      const state = {
        ...claim,
        url,
        claimed_at: now,
        navigation_started_at: now,
        owner_heartbeat_at: now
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
    async function finishTikTokRevisit(active, response, observed, username) {
      if (!active || !active.content_id) return;
      const stored = Number(response && response.upload && response.upload.stored || 0);
      const status = stored > 0 ? "success" : observed > 0 ? "failed" : "no_media";
      const reason = stored > 0 ? "detail_page_harvested" : observed > 0 ? "detail_page_zero_store" : "detail_page_no_media";
      await sendTikTokRevisitResult(active, {
        type: "tiktokRevisitResult",
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status,
        reason,
        observed,
        stored,
        username: username || active.username || null
      });
    }
    function tiktokProgressKey() {
      return "uc_tiktok_zero_progress_" + location.pathname.replace(/[^A-Za-z0-9_/-]/g, "_").slice(0, 180);
    }
    function tiktokBumpZeroProgress() {
      const key = tiktokProgressKey();
      const value = lsNum(key) + 1;
      lsSet(key, String(value));
      return value;
    }
    function tiktokClearZeroProgress() {
      lsSet(tiktokProgressKey(), "0");
    }
    async function tiktokReportPageHealth(status, reason, counts) {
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
          ...counts || {}
        }
      }).catch(() => null);
    }
    const BROWSER_MEDIA_REVISIT_PLATFORMS = /* @__PURE__ */ new Set(["instagram", "x", "threads", "facebook", "lemon8"]);
    function browserMediaRevisitKey(platform) {
      return "uc_browser_media_revisit_active_" + platform;
    }
    async function currentBrowserMediaRevisit(platform) {
      const key = browserMediaRevisitKey(platform);
      try {
        const stored = await chrome.storage.local.get([key]);
        const active = stored && stored[key] ? stored[key] : null;
        if (active && active.content_id && active.platform === platform) return active;
        if (active) await chrome.storage.local.remove([key]).catch(() => {
        });
      } catch (_) {
      }
      try {
        const legacy = JSON.parse(localStorage.getItem(key) || "null");
        if (legacy && legacy.content_id && legacy.platform === platform) {
          await chrome.storage.local.set({ [key]: legacy }).catch(() => {
          });
          lsRemove(key);
          return legacy;
        }
        lsRemove(key);
      } catch (e) {
        lsRemove(key);
      }
      return null;
    }
    async function saveBrowserMediaRevisitState(platform, value) {
      const key = browserMediaRevisitKey(platform);
      try {
        await chrome.storage.local.set({ [key]: value });
        lsRemove(key);
        return true;
      } catch (e) {
        return false;
      }
    }
    async function clearBrowserMediaRevisitState(platform) {
      const key = browserMediaRevisitKey(platform);
      try {
        await chrome.storage.local.remove([key]);
      } catch (_) {
      }
      lsRemove(key);
    }
    function deferNavigationForForcedRecovery(platform) {
      if (!ONE_SHOT_RUNNING) return false;
      return /browser_content_stale|stale/i.test(ONE_SHOT_REASON || "");
    }
    function forcedRecoveryMode(platform) {
      return deferNavigationForForcedRecovery(platform);
    }
    async function reportBrowserRecoveryProbe(platform, username, meta = {}) {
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
          ...meta
        }
      }, { timeoutMs: 8e3 }).catch(() => null);
      return null;
    }
    function browserMediaRevisitUrlOk(platform, url) {
      if (!url || !/^https?:\/\//i.test(url)) return false;
      try {
        const u = new URL(url);
        if (platform === "x") {
          return /^(x|twitter)\.com$/i.test(u.hostname.replace(/^www\./, "")) && /^\/[A-Za-z0-9_]{1,20}\/status\/\d+/.test(u.pathname);
        }
        if (platform === "threads") {
          return /^(threads\.com|threads\.net)$/i.test(u.hostname.replace(/^www\./, "")) && /^\/@[^/]+\/post\//.test(u.pathname);
        }
        if (platform === "instagram") {
          return /(^|\.)instagram\.com$/i.test(u.hostname) && /^\/(?:p|reel|reels|tv|stories)\//.test(u.pathname);
        }
        if (platform === "tiktok") {
          return /^(?:www\.)?tiktok\.com$/i.test(u.hostname) && /^\/@[^/]+\/(?:video|photo)\/\d+\/?$/i.test(u.pathname);
        }
        if (platform === "facebook") {
          return /(^|\.)facebook\.com$/i.test(u.hostname) && (/\/(posts|photos|videos)\//.test(u.pathname) || /^\/(?:photo|permalink|story)\.php/i.test(u.pathname));
        }
        if (platform === "lemon8") {
          return /lemon8/i.test(u.hostname) && (/\/@[^/]+/.test(u.pathname) || /\/\d{6,}/.test(u.pathname));
        }
      } catch (e) {
      }
      return false;
    }
    const BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS = 12e4;
    async function sendBrowserMediaRevisitResult(platform, active, result) {
      if (!active || !active.content_id) return false;
      const payload = result || active.result_pending || {
        type: "browserMediaRevisitResult",
        platform,
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status: "failed",
        reason: "detail_result_missing",
        username: active.username || null
      };
      const response = await send(payload, { retries: 2, timeoutMs: 12e3 }).catch(() => null);
      if (response && response.ok) {
        await clearBrowserMediaRevisitState(platform);
        return true;
      }
      await saveBrowserMediaRevisitState(platform, {
        ...active,
        platform,
        result_pending: payload
      });
      return false;
    }
    async function maybeStartBrowserMediaRevisit(platform, owner, { allowNew = true } = {}) {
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
            username: active.username || owner || null
          });
          return { ...active, navigating: true };
        }
        const tabId2 = await browserRevisitTabId();
        if (tabId2 === null) return { ...active, navigating: true };
        if (active.tab_id != null && Number(active.tab_id) !== tabId2) {
          const ownerTab = await browserRevisitTabState(active.tab_id, platform, activeUrl);
          const heartbeat = Number(active.owner_heartbeat_at || active.navigation_started_at || active.claimed_at || 0);
          const age = Date.now() - heartbeat;
          const ownerAtTarget = Boolean(ownerTab && ownerTab.exists && ownerTab.at_target);
          const timeout = ownerTab ? ownerAtTarget ? BROWSER_REVISIT_RESULT_TIMEOUT_MS : BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS : BROWSER_REVISIT_RESULT_TIMEOUT_MS;
          const reason = ownerTab && ownerTab.exists === false ? "detail_tab_closed" : age > timeout ? ownerTab ? ownerAtTarget ? "detail_result_timeout" : "detail_navigation_timeout" : "detail_tab_owner_unresponsive" : null;
          if (reason) {
            await sendBrowserMediaRevisitResult(platform, active, {
              type: "browserMediaRevisitResult",
              platform,
              content_id: active.content_id,
              claim_attempt: active.attempts ?? null,
              status: "failed",
              reason,
              username: active.username || owner || null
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
              username: active.username || owner || null
            });
            return { ...active, navigating: true };
          }
          active.tab_id = tabId2;
        }
        active.owner_heartbeat_at = Date.now();
        if (!await saveBrowserMediaRevisitState(platform, active)) {
          await sendBrowserMediaRevisitResult(platform, active, {
            type: "browserMediaRevisitResult",
            platform,
            content_id: active.content_id,
            claim_attempt: active.attempts ?? null,
            status: "deferred",
            reason: "browser_storage_unavailable",
            username: active.username || owner || null
          });
          return null;
        }
        await armBrowserRevisitWatchdog("browser", platform, active);
        if (!browserMediaRevisitPageMatches(platform, location.href, activeUrl) && Date.now() - Number(active.navigation_started_at || active.claimed_at || Date.now()) > BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS) {
          await sendBrowserMediaRevisitResult(platform, active, {
            type: "browserMediaRevisitResult",
            platform,
            content_id: active.content_id,
            claim_attempt: active.attempts ?? null,
            status: "failed",
            reason: "detail_navigation_timeout",
            username: active.username || owner || null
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
      if (platform === "instagram" && !hasInstagramRevisitBudget()) return null;
      const reply = await send(
        { type: "getBrowserMediaRevisitTarget", platform, owner: owner || null },
        { retries: 0, timeoutMs: 8e3 }
      ).catch(() => null);
      const target = reply && reply.target;
      if (!target || !target.content_id) return null;
      const claim = { ...target, platform, tab_id: tabId };
      if (platform === "instagram" && !consumeInstagramRevisitBudget()) {
        await sendBrowserMediaRevisitResult(platform, claim, {
          type: "browserMediaRevisitResult",
          platform,
          content_id: target.content_id,
          claim_attempt: target.attempts ?? null,
          status: "deferred",
          reason: "instagram_revisit_budget_race",
          username: target.username || owner || null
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
          username: target.username || owner || null
        });
        return { ...target, platform, navigating: true };
      }
      const now = Date.now();
      const state = {
        ...claim,
        url,
        claimed_at: now,
        navigation_started_at: now,
        owner_heartbeat_at: now
      };
      if (!await saveBrowserMediaRevisitState(platform, state)) {
        await sendBrowserMediaRevisitResult(platform, claim, {
          type: "browserMediaRevisitResult",
          platform,
          content_id: target.content_id,
          claim_attempt: target.attempts ?? null,
          status: "deferred",
          reason: "browser_storage_unavailable",
          username: target.username || owner || null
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
    async function finishBrowserMediaRevisit(platform, active, response, observed, username) {
      if (!active || !active.content_id) return;
      const upload = response && response.upload ? response.upload : {};
      const attempted = Number(upload.attempted || 0);
      const deferred = Number(upload.deferred || 0);
      const accepted = Number(upload.accepted ?? upload.stored ?? 0);
      const stored = Number(upload.stored ?? accepted ?? 0);
      const allDeferred = observed > 0 && accepted === 0 && deferred > 0;
      const status = allDeferred ? "deferred" : observed > 0 && (!attempted || accepted > 0) ? "success" : observed > 0 ? "failed" : "no_media";
      const reason = allDeferred ? "deferred_upload_budget" : observed > 0 ? attempted && accepted <= 0 ? "detail_page_upload_failed" : "detail_page_harvested" : "detail_page_no_media";
      await sendBrowserMediaRevisitResult(platform, active, {
        type: "browserMediaRevisitResult",
        platform,
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status,
        reason,
        observed,
        stored,
        username: username || active.username || null
      });
    }
    function markBrowserMediaRevisitItems(platform, sink, active) {
      if (!active || !active.content_id || !sink || !Array.isArray(sink.items)) return;
      const hasVideo = sink.items.some(
        (it) => it && (String(it.content_type || "").toLowerCase() === "video" || it.browser_upload_only === true)
      );
      sink.items.forEach((it) => {
        const isVideo = String(it && it.content_type || "").toLowerCase() === "video" || it && it.browser_upload_only === true;
        const isTarget = it && it.content_id && String(it.content_id) === String(active.content_id);
        if (!hasVideo || isVideo || isTarget) {
          it.browser_upload = true;
        }
        it.meta = {
          ...it.meta || {},
          revisit_content_id: active.content_id,
          revisit_reason: active.reason || null,
          revisit_platform: platform
        };
      });
    }
    const TIKTOK_COMMENTS_DONE_KEY = "uc_tiktok_comments_done_v2";
    const TIKTOK_COMMENTS_REFETCH_MS = 12 * 60 * 60 * 1e3;
    const TIKTOK_COMMENTS_MAX_PER_CYCLE = 6;
    const TIKTOK_COMMENT_PAGES_MAX = 5;
    const TIKTOK_COMMENT_REPLIES_MAX_PER_VIDEO = 3;
    function tiktokCommentsDoneMap() {
      let done = {};
      try {
        done = JSON.parse(localStorage.getItem(TIKTOK_COMMENTS_DONE_KEY) || "{}");
      } catch (e) {
        done = {};
      }
      return done && typeof done === "object" && !Array.isArray(done) ? done : {};
    }
    function tiktokCommentsClaim(videoId) {
      const done = tiktokCommentsDoneMap();
      const now = Date.now();
      if (Number(done[videoId] || 0) > now - TIKTOK_COMMENTS_REFETCH_MS) return false;
      done[videoId] = now;
      const entries = Object.entries(done).filter(([, t]) => Number(t) > now - TIKTOK_COMMENTS_REFETCH_MS).sort((a, b) => Number(b[1]) - Number(a[1])).slice(0, 500);
      try {
        localStorage.setItem(TIKTOK_COMMENTS_DONE_KEY, JSON.stringify(Object.fromEntries(entries)));
      } catch (e) {
      }
      return true;
    }
    async function fetchTikTokCommentJson(url, videoId) {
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
    async function fetchAndSendTikTokComments(videoId, surface) {
      const comments = [];
      const seen = /* @__PURE__ */ new Set();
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
      const replyParents = comments.filter((c) => Number(c.reply_count || 0) > 0).sort((a, b) => Number(b.reply_count || 0) - Number(a.reply_count || 0)).slice(0, TIKTOK_COMMENT_REPLIES_MAX_PER_VIDEO);
      for (const parent of replyParents) {
        const replyUrl = "/api/comment/list/reply/?aid=1988&app_language=en&count=20&cursor=0&item_id=" + encodeURIComponent(videoId) + "&comment_id=" + encodeURIComponent(parent.platform_comment_id);
        const res = await fetchTikTokCommentJson(replyUrl, videoId);
        if (res.walled || !res.json) break;
        const replies = tiktokCommentsFromApi(res.json).map((r) => ({ ...r, parent_comment_id: parent.platform_comment_id }));
        addComments(replies);
        await sleep(jitter(1400));
      }
      if (!comments.length) return 0;
      await send({ type: "comments", platform: "tiktok", post_id: videoId, comments, collection_surface: surface }, { timeoutMs: 2e4 });
      clog("info", `tiktok \xB7 +${comments.length} comment(s) for video ${videoId}`, "tiktok");
      return comments.length;
    }
    async function sendTikTokVideoPageComments(owner) {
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
    async function sendTikTokPostComments(owner, posts, surface) {
      let total = 0;
      let fetched = 0;
      const candidates = (Array.isArray(posts) ? posts : []).filter((p) => p && /^\d{6,25}$/.test(String(p.platform_post_id || "")) && Number(p.comments_count || 0) > 0).sort((a, b) => Number(b.comments_count || 0) - Number(a.comments_count || 0));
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
    const tiktok = {
      id: "tiktok",
      host: "www.tiktok.com",
      label: "TikTok",
      entity() {
        const m = location.pathname.match(/^\/@([^/?#]+)/);
        return m ? m[1] : "feed";
      },
      async runCycle() {
        const entity = this.entity();
        const owner = ownerFromStoredOrDom("tiktok", () => {
          const state2 = parseEmbeddedState(["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "sigi-persisted-data"]);
          const scope = state2 && state2.__DEFAULT_SCOPE__;
          return scope && scope["webapp.app-context"] && scope["webapp.app-context"].user && scope["webapp.app-context"].user.uniqueId || state2 && state2.AppContext && state2.AppContext.user && state2.AppContext.user.uniqueId || "";
        });
        await sendTikTokVideoPageComments(owner);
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
            followersPath: new RegExp("^/@" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/followers/?$", "i")
          },
          homeUrl: "https://www.tiktok.com/following"
        })) return { targets: 1, saved: 0, discovered: 0 };
        const revisit = await maybeStartTikTokRevisit(owner);
        if (revisit && revisit.navigating) {
          if (/\/@[^/?#]+\/video\/\d+/.test(location.pathname)) {
            const dwellNow = Date.now();
            let dwell = null;
            try {
              dwell = (await chrome.storage.local.get("uc_tiktok_dwell")).uc_tiktok_dwell || null;
            } catch (e) {
              dwell = null;
            }
            const sameUrl = dwell && dwell.url === location.href;
            const cycles = sameUrl ? Number(dwell.cycles || 1) + 1 : 1;
            const since = sameUrl && Number(dwell.since || 0) > 0 ? Number(dwell.since) : dwellNow;
            if (sameUrl && (cycles > 2 || dwellNow - since > 8 * 60 * 1e3)) {
              try {
                await chrome.storage.local.remove("uc_tiktok_dwell");
              } catch (e) {
              }
              clog("info", `TikTok dwell guard: leaving ${location.pathname} for /following`, "tiktok");
              await sleep(jitter(1200));
              location.href = "https://www.tiktok.com/following";
              return { targets: 1, saved: 0, discovered: 0, navigating: true };
            }
            try {
              await chrome.storage.local.set({ uc_tiktok_dwell: { url: location.href, since, cycles } });
            } catch (e) {
            }
          }
          return { targets: 1, saved: 0, discovered: 0 };
        }
        const detailVisitKey = "uc_tiktok_detail_visit_last";
        const lastDetailVisit = Number(localStorage.getItem(detailVisitKey) || "0");
        const onDetailPage = /\/@[^/?#]+\/video\/\d+/.test(location.pathname);
        if (!revisit && onDetailPage && lastDetailVisit && Date.now() - lastDetailVisit < 6e4) {
          const state2 = parseEmbeddedState(["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "sigi-persisted-data"]);
          if (state2) {
            const structured = tiktokStructuredState(state2, "");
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
          try {
            dwell = (await chrome.storage.local.get("uc_tiktok_dwell")).uc_tiktok_dwell || null;
          } catch (e) {
            dwell = null;
          }
          const sameUrl = dwell && dwell.url === location.href;
          const cycles = sameUrl ? Number(dwell.cycles || 1) + 1 : 1;
          const since = sameUrl && Number(dwell.since || 0) > 0 ? Number(dwell.since) : dwellNow;
          if (sameUrl && (cycles > 2 || dwellNow - since > 8 * 60 * 1e3)) {
            try {
              await chrome.storage.local.remove("uc_tiktok_dwell");
            } catch (e) {
            }
            clog("info", `TikTok dwell guard: leaving ${location.pathname} for /following`, "tiktok");
            await sleep(jitter(1200));
            location.href = "https://www.tiktok.com/following";
            return { targets: 1, saved: 0, discovered: 0, navigating: true };
          }
          try {
            await chrome.storage.local.set({ uc_tiktok_dwell: { url: location.href, since, cycles } });
          } catch (e) {
          }
        }
        const forcedRecovery = forcedRecoveryMode("tiktok");
        clog("info", `cycle start on @${entity}`, "tiktok");
        const sink = makeSink();
        let userCount = 0;
        await autoScroll(forcedRecovery ? 3 : 10, 1400, forcedRecovery ? 800 : 1800, {
          maxPauseMs: forcedRecovery ? 1500 : 3500
        });
        const state = parseEmbeddedState(["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "sigi-persisted-data"]);
        if (/^\/@[^/?#]+\/?$/.test(location.pathname || "")) {
          const avatar = document.querySelector('[data-e2e="user-avatar"] img, [data-e2e="user-avatar"] picture img');
          const profile = {
            username: entity,
            bio: textOf('[data-e2e="user-bio"]'),
            followers_count: compactCount(textOf('[data-e2e="followers-count"]')),
            profile_pic_url: avatar && (avatar.currentSrc || avatar.src) || null,
            metadata: { source: "tiktok_profile_dom_canary", page_url: location.href }
          };
          if (!hasVisibleVerifiedBadge(document.body) && !hasVisibleTikTokMerchantTag(document.body) && (profile.followers_count === null || profile.followers_count <= INTIMATE_MAX_PROFILE_FOLLOWERS) && (profile.bio || profile.followers_count != null || profile.profile_pic_url)) {
            sendSideEffect({ type: "profile", platform: "tiktok", profile }, "tiktok", `TikTok @${entity} profile canary`, { timeoutMs: 12e3 });
          }
        }
        let structuredPosts = [];
        let structuredCommentsByPost = /* @__PURE__ */ new Map();
        if (state) {
          deepCollectMedia(state, sink, entity, 0, "tiktok");
          const structured = tiktokStructuredState(state, entity === "feed" ? "" : entity);
          if (structured.posts.length) {
            structuredPosts = structured.posts;
            structuredCommentsByPost = structured.commentsByPost;
            clog("info", `TikTok embedded state: ${structuredPosts.length} posts`, "tiktok");
          }
        }
        if (earlyTikTokApiData && Array.isArray(earlyTikTokApiData.media)) {
          earlyTikTokApiData.media.forEach((m) => sink.add(m));
        }
        if (!structuredPosts.length && /\/following\/?$/.test(location.pathname)) {
          clog("info", `TikTok: attempting API extraction, owner=${owner}`, "tiktok");
          const apiData = earlyTikTokApiData || await fetchTikTokFollowingFeed(owner);
          clog("info", `TikTok: API result=${apiData ? apiData.posts.length : "null"}`, "tiktok");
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
        const videoIds = [];
        const collectVideoIds = (obj, depth = 0) => {
          if (!obj || depth > 6) return;
          if (Array.isArray(obj)) {
            obj.forEach((item) => collectVideoIds(item, depth + 1));
            return;
          }
          if (typeof obj !== "object") return;
          const id = obj.id || obj.awemeId || obj.aweme_id;
          const authorObj = obj.author && typeof obj.author === "object" ? obj.author : null;
          const author = authorObj && (authorObj.uniqueId || authorObj.unique_id) || null;
          if (id && author && (obj.video || obj.imagePost) && !hasVerifiedCreator(obj, "tiktok") && !embeddedPostExceedsEngagementLimit(obj)) {
            videoIds.push({ id: String(id), author });
          }
          Object.values(obj).forEach((child) => {
            if (child && typeof child === "object") collectVideoIds(child, depth + 1);
          });
        };
        if (state) collectVideoIds(state);
        for (const post of structuredPosts) {
          if (post.platform_post_id && post.author_username) {
            videoIds.push({ id: String(post.platform_post_id), author: post.author_username });
          }
        }
        if (videoIds.length) {
          tiktokQueueDetailVisit(videoIds);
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
              meta: { tiktok_asset_role: "dom_video", page_url: location.href }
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
              meta: { tiktok_asset_role: "poster", page_url: location.href }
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
          if (w && w < 160 || h && h < 160) return;
          sink.add({
            content_id: "img_" + urlId(u),
            content_type: "photo",
            url: u,
            entity_name: entity,
            kind: "post",
            meta: { tiktok_asset_role: "dom_image", width: w || null, height: h || null, page_url: location.href }
          });
        });
        const activeRevisit = currentTikTokRevisit();
        sink.items.forEach((it) => {
          it.meta = { ...it.meta || {}, page_url: location.href };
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
          useful_nodes: usefulNodes
        };
        const response = sink.items.length ? await send({ type: "ingest", platform: "tiktok", username: entity, items: sink.items }) : await send({
          type: "ingest",
          platform: "tiktok",
          username: entity,
          items: [],
          record_empty: true,
          probe_reason: "no_dom_media_candidates",
          probe_meta: { ...progressCounts, content_counts: counts, page_url: location.href }
        }, { timeoutMs: 12e3 }).catch(() => null);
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
      }
    };
    function lemon8HandleFromHref(href) {
      try {
        const u = new URL(href || "", location.href);
        const parts = u.pathname.split("/").filter(Boolean);
        const reserved = /* @__PURE__ */ new Set(["feed", "foryou", "fashion", "beauty", "food", "travel", "home", "topic", "search"]);
        for (const part of parts) {
          if (part.startsWith("@") && /^[A-Za-z0-9_.-]{2,64}$/.test(part.slice(1))) return part.slice(1);
        }
        if (parts[0] && !reserved.has(parts[0].toLowerCase()) && /^[A-Za-z0-9_.-]{2,64}$/.test(parts[0])) return parts[0];
      } catch (e) {
      }
      return "";
    }
    function lemon8NoteIdFromHref(href) {
      try {
        const u = new URL(href || "", location.href);
        const m = u.pathname.match(/\/(\d{6,})(?:$|[/?#])/);
        return m ? m[1] : "";
      } catch (e) {
        return "";
      }
    }
    function lemon8TopicFromHref(href) {
      try {
        const u = new URL(href || "", location.href);
        const parts = u.pathname.split("/").filter(Boolean);
        if ((parts[0] || "").toLowerCase() !== "topic" || !parts[1]) return "";
        const topic = decodeURIComponent(parts[1]).trim().replace(/^#/, "").replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 80);
        return topic ? "topic_" + topic : "topic";
      } catch (e) {
        return "";
      }
    }
    function lemon8MediaUrl(u) {
      if (!u || !/^https?:/i.test(u)) return false;
      if (!/lemon8|byteimg|ibytedtos|muscdn|p16|p19|tos-/i.test(u)) return false;
      if (/emoji|icon|logo|sprite|placeholder/i.test(u)) return false;
      return true;
    }
    function lemon8CollectDomUsers() {
      const byUser = /* @__PURE__ */ new Map();
      const add = (username, data = {}) => {
        username = String(username || "").trim().replace(/^@/, "");
        if (!/^[A-Za-z0-9_.-]{2,64}$/.test(username)) return;
        const prev = byUser.get(username) || { username };
        byUser.set(username, {
          ...prev,
          display_name: prev.display_name || data.display_name || null,
          profile_pic_url: prev.profile_pic_url || data.profile_pic_url || null
        });
      };
      document.querySelectorAll('a[href*="/@"]').forEach((a) => {
        try {
          const username = lemon8HandleFromHref(a.getAttribute("href") || a.href || "");
          if (!username) return;
          const text = (a.innerText || a.textContent || "").trim().split(/\n+/).map((s) => s.trim()).find((s) => s && !s.startsWith("@") && s.length < 80);
          const avatar = [...a.querySelectorAll("img")].map((im) => ({
            im,
            urls: imageUrlsFromElement(im).filter((u) => lemon8MediaUrl(u))
          })).find(({ im, urls }) => {
            if (!urls.length) return false;
            if (urls.some((u) => /avatar|profile/i.test(u))) return true;
            try {
              const w = im.naturalWidth || im.width || 0;
              const h = im.naturalHeight || im.height || 0;
              const r = im.getBoundingClientRect && im.getBoundingClientRect();
              return w && h && w <= 180 && h <= 180 || r && r.width && r.height && r.width <= 96 && r.height <= 96;
            } catch (e) {
              return false;
            }
          });
          const avatarUrl = avatar ? avatar.urls[0] : null;
          add(username, { display_name: text || null, profile_pic_url: avatarUrl });
        } catch (e) {
        }
      });
      return [...byUser.values()];
    }
    function lemon8CardForElement(el) {
      try {
        return el.closest('a[href*="/@"], article, [role="article"], [data-e2e], [data-testid]') || el.parentElement;
      } catch (e) {
        return el.parentElement;
      }
    }
    function lemon8CollectDomMedia(sink, pageEntity) {
      const addCandidate = (url, el, role = "dom_image", contentType = "photo") => {
        if (!lemon8MediaUrl(url)) return;
        if (contentType === "photo" && el && imageLooksTooSmall(el, 160)) return;
        if (/avatar/i.test(url) && role !== "video_poster") return;
        const card = lemon8CardForElement(el || document.body);
        if (postEngagementExceedsLimit(card)) return;
        const link = card && (card.matches && card.matches("a[href]") ? card : card.querySelector && card.querySelector('a[href*="/@"]'));
        const href = link ? link.getAttribute("href") || link.href || "" : "";
        const author = lemon8HandleFromHref(href) || (/^(feed|foryou|fashion)$/i.test(pageEntity) ? "" : pageEntity);
        const noteId = lemon8NoteIdFromHref(href);
        let postUrl = null;
        try {
          postUrl = href ? new URL(href, location.href).href : null;
        } catch (e) {
        }
        let width = null, height = null;
        try {
          width = el.naturalWidth || el.videoWidth || el.clientWidth || null;
          height = el.naturalHeight || el.videoHeight || el.clientHeight || null;
        } catch (e) {
        }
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
            height
          }
        });
      };
      document.querySelectorAll("img").forEach((im) => {
        imageUrlsFromElement(im).forEach((u) => addCandidate(u, im, "dom_image", "photo"));
      });
      document.querySelectorAll('[style*="background"]').forEach((el) => {
        urlsFromCssValue(el.getAttribute("style") || "").forEach((u) => addCandidate(u, el, "css_background", "photo"));
      });
      document.querySelectorAll("video").forEach((v) => {
        try {
          if (v.poster) addCandidate(v.poster, v, "video_poster", "photo");
        } catch (e) {
        }
        try {
          const src = v.currentSrc || v.src;
          if (src) addCandidate(src, v, "video", "video");
        } catch (e) {
        }
      });
    }
    const lemon8 = {
      id: "lemon8",
      host: "www.lemon8-app.com",
      label: "Lemon8",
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
          maxPauseMs: forcedRecovery ? 1500 : 3500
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
          const seen = /* @__PURE__ */ new Set();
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
          probe_meta: { users: uniqueUserCount }
        };
        const ingestResponse = forcedRecovery ? (sendSideEffect(
          ingestPayload,
          "lemon8",
          `Lemon8 ${entity} forced media write`,
          { timeoutMs: 3e4 }
        ), null) : await send(ingestPayload, { timeoutMs: 45e3 });
        if (activeMediaRevisit) {
          await finishBrowserMediaRevisit("lemon8", activeMediaRevisit, ingestResponse, sink.items.length, entity);
        }
        if (uniqueUsers.length) {
          const usersPayload = { type: "users", platform: "lemon8", context: "author", users: uniqueUsers };
          if (forcedRecovery) {
            sendSideEffect(usersPayload, "lemon8", "Lemon8 author write", { timeoutMs: 12e3 });
          } else {
            await send(usersPayload, { timeoutMs: 25e3 });
          }
        }
        return { targets: 1, saved: sink.items.length, discovered: users.length };
      }
    };
    function xStatusHref(root) {
      try {
        const link = root && root.querySelector && root.querySelector('a[href*="/status/"]');
        return (link && (link.getAttribute("href") || "")).replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "").split("?")[0];
      } catch (e) {
        return "";
      }
    }
    function xVerifiedBadge(root) {
      if (!root || root.nodeType === 9) return false;
      const nameRegion = root.matches && root.matches('[data-testid="User-Name"],[data-testid="UserName"]') ? root : root.querySelector && root.querySelector('[data-testid="User-Name"],[data-testid="UserName"]');
      if (!nameRegion) return false;
      return Boolean(nameRegion.querySelector(
        '[data-testid="icon-verified"], [aria-label="Verified account"], [aria-label="Verified"]'
      ));
    }
    function threadsVerifiedBadge(root) {
      if (!root || !root.querySelectorAll) return false;
      const authorLink = root.matches && root.matches('a[href*="/@"]') ? root : root.querySelector('a[href*="/@"]');
      if (!authorLink) return false;
      const authorRegion = authorLink.closest("header") || authorLink.parentElement;
      if (!authorRegion) return false;
      const elements = [authorRegion, ...authorRegion.querySelectorAll("[aria-label],[title]")];
      return elements.some((element) => [
        element.getAttribute && element.getAttribute("aria-label"),
        element.getAttribute && element.getAttribute("title")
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
        element.textContent
      ].some((label) => {
        const normalized = String(label || "").normalize("NFKC").trim().toLowerCase();
        if (/\bnot\b.{0,16}\bverified\b|\b(?:un|non)[\s-]*verified\b/.test(normalized)) return false;
        return /\bverified\b/.test(normalized) || /\bsponsored\b/.test(normalized) || /\bsuggested for you\b/.test(normalized);
      }));
    }
    function xTweetRoots() {
      const roots = [];
      const seen = /* @__PURE__ */ new Set();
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
          const caption = textEl ? (textEl.innerText || "").trim().slice(0, 2e3) : null;
          const grp = art.querySelector('[role="group"][aria-label]');
          const al = grp ? grp.getAttribute("aria-label") || "" : "";
          const num = (re) => {
            const x2 = al.match(re);
            return x2 ? compactCount(x2[1]) : null;
          };
          const likes_count = num(/([\d,.]+\s*[KMB]?)\s+like/i);
          const reposts_count = num(/([\d,.]+\s*[KMB]?)\s+repost/i);
          if (likes_count && likes_count > INTIMATE_MAX_POST_LIKES || reposts_count && reposts_count > 50) return;
          const timeEl = art.querySelector("time[datetime]");
          const takenAtMs = timeEl ? Date.parse(timeEl.getAttribute("datetime") || "") : NaN;
          const allText = (art.innerText || "").trim();
          const replyTo = (allText.match(/Replying to\s+@([A-Za-z0-9_]{1,20})/i) || [])[1] || null;
          const quote = (() => {
            const links = [...art.querySelectorAll('a[href*="/status/"]')].map((a) => (a.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "").split("?")[0]).map((h) => h.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/)).filter(Boolean).map((mm) => ({ author: mm[1], id: mm[2], href: `/${mm[1]}/status/${mm[2]}` }));
            return links.find((item) => item.id !== pid) || null;
          })();
          const reposted = (() => {
            const m2 = allText.match(/@([A-Za-z0-9_]{1,20})\s+reposted/i);
            return m2 ? m2[1] : null;
          })();
          posts.push({
            platform_post_id: pid,
            author_username: author,
            caption: caption || null,
            comments_count: num(/([\d,.]+\s*[KMB]?)\s+repl/i),
            reposts_count,
            likes_count,
            views_count: num(/([\d,.]+\s*[KMB]?)\s+view/i),
            media_type: "tweet",
            taken_at: Number.isFinite(takenAtMs) ? Math.floor(takenAtMs / 1e3) : null,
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
              retweeted_author_username: reposted
            }
          });
        } catch (e) {
        }
      });
      return posts;
    }
    function xPostExceedsEngagementLimit(root) {
      try {
        const group = root && root.querySelector && root.querySelector('[role="group"][aria-label]');
        const label = group ? group.getAttribute("aria-label") || "" : "";
        const count = (re) => {
          const match = label.match(re);
          return match ? compactCount(match[1]) : null;
        };
        const likes_count = count(/([\d,.]+\s*[KMB]?)\s+like/i);
        const reposts_count = count(/([\d,.]+\s*[KMB]?)\s+repost/i);
        return likes_count && likes_count > INTIMATE_MAX_POST_LIKES || reposts_count && reposts_count > 50;
      } catch (e) {
        return false;
      }
    }
    function allowForYouFeedPass(platform) {
      try {
        return lsGet("uc_allow_for_you_feed", "0") === "1" || lsGet("uc_" + platform + "_allow_for_you_feed", "0") === "1";
      } catch (e) {
        return false;
      }
    }
    async function xSelectTab(name) {
      try {
        const tab = [...document.querySelectorAll('[role="tab"], a[role="tab"]')].find((t) => (t.textContent || "").trim().toLowerCase() === name.toLowerCase());
        if (tab) {
          if (tab.getAttribute("aria-selected") !== "true") {
            tab.scrollIntoView({ block: "center" });
            tab.click();
            await sleep(jitter(2500));
          }
          return true;
        }
      } catch (e) {
      }
      return false;
    }
    function compactCount(s) {
      const m = String(s || "").replace(/,/g, "").match(/([\d.]+)\s*([KMB])?/i);
      if (!m) return null;
      const mult = { K: 1e3, M: 1e6, B: 1e9 }[(m[2] || "").toUpperCase()] || 1;
      const n = Number(m[1]) * mult;
      return Number.isFinite(n) ? Math.round(n) : null;
    }
    function textOf(sel, root = document) {
      try {
        const el = root.querySelector(sel);
        return el ? (el.innerText || el.textContent || "").trim() : null;
      } catch (e) {
        return null;
      }
    }
    function xProfileCount(handle, suffix) {
      try {
        const re = new RegExp("^/?" + handle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/" + suffix + "/?$", "i");
        const a = [...document.querySelectorAll("a[href]")].find((el) => re.test((el.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?x\.com/i, "")));
        return compactCount(a && a.innerText);
      } catch (e) {
        return null;
      }
    }
    function xStatusContext(root) {
      try {
        const href = xStatusHref(root);
        const m = href.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/);
        if (m) return { author: m[1], post_id: m[2], href };
      } catch (e) {
      }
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
          post_url: context.href ? "https://x.com" + context.href : null
        }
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
          post_url: context.href ? "https://x.com" + context.href : null
        }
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
        } catch (e) {
        }
      });
      root.querySelectorAll("video").forEach((v) => {
        const tweet = v.closest('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]');
        if (xVerifiedBadge(tweet) || xPostExceedsEngagementLimit(tweet)) return;
        addXMediaCandidate(sink, v.poster, entity, "poster", context);
        const u = v.currentSrc || v.src || v.querySelector("source") && v.querySelector("source").src;
        addXVideoCandidate(sink, u, entity, "video", context);
        v.querySelectorAll("source[src]").forEach((source) => addXVideoCandidate(sink, source.src, entity, "video_source", context));
      });
      root.querySelectorAll("[style]").forEach((el) => {
        const tweet = el.closest('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]');
        if (xVerifiedBadge(tweet) || xPostExceedsEngagementLimit(tweet)) return;
        if (elementLooksTooSmall(el, 120)) return;
        try {
          urlsFromCssValue(el.getAttribute("style") || "").forEach((u) => addXMediaCandidate(sink, u, entity, "css_bg", context));
        } catch (e) {
        }
      });
    }
    function scrapeXProfile(handle) {
      const username = (handle || "").trim().replace(/^@/, "");
      if (!username || username === "timeline") return null;
      const body = document.body ? document.body.innerText || "" : "";
      if (/account doesn['’]t exist|profile not found|page doesn['’]t exist/i.test(body)) return null;
      const nameBlock = document.querySelector('[data-testid="UserName"]');
      const nameLines = (nameBlock && nameBlock.innerText || "").split("\n").map((s) => s.trim()).filter(Boolean);
      const displayName = nameLines.find((s) => !s.startsWith("@") && !/^(Follow|Following|Subscribe)$/i.test(s)) || null;
      const avatar = [...document.querySelectorAll('img[src*="profile_images"]')].map((im) => im.currentSrc || im.src).find(Boolean) || null;
      const external = (() => {
        const a = document.querySelector('[data-testid="UserUrl"] a[href]');
        return a ? a.href || a.getAttribute("href") : null;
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
        metadata: { source: "x_dom_profile", url: location.href }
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
      } catch (e) {
        return false;
      }
    }
    function xIsStatusPage() {
      return /^\/[A-Za-z0-9_]{1,20}\/status\/\d+/.test(location.pathname);
    }
    function xIsMediaTab() {
      return /^\/[A-Za-z0-9_]{1,20}\/media\/?$/.test(location.pathname);
    }
    function xProfileUnavailable() {
      try {
        const body = document.body ? document.body.innerText || "" : "";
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
        if (/^(?:www\.)?(?:x\.com|twitter\.com)$/i.test(observed.hostname) && /^\/i\/api\/2\//.test(observed.pathname) && !/graphql/i.test(observed.pathname)) {
          latestObservedXhrGet = observed.href;
        }
      } catch (e) {
      }
    }
    async function recoverWithObservedXhrGet() {
      const wallKey2 = "uc_x_observed_get_recovery_wall";
      const previous = lsNum(wallKey2);
      if (!latestObservedXhrGet || previous && previous > Date.now()) return false;
      const controller = new AbortController();
      const deadline = setTimeout(() => controller.abort(), 8e3);
      try {
        const response = await fetch(latestObservedXhrGet, {
          method: "GET",
          credentials: "include",
          signal: controller.signal
        });
        lsSet(wallKey2, String(Date.now() + 10 * 6e4));
        return response.ok;
      } catch (e) {
        lsSet(wallKey2, String(Date.now() + 10 * 6e4));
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
        const seen = /* @__PURE__ */ new Set();
        document.querySelectorAll('a[href*="/status/"]').forEach((a) => {
          const href = (a.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "").split("?")[0];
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
          ...counts || {}
        }
      }).catch(() => null);
    }
    async function xReportProfileTarget(username, status, reason, owner) {
      if (!username || username === "timeline") return;
      await send({
        type: "xProfileTargetResult",
        username,
        status: status || "success",
        reason: reason || null,
        owner: owner || null
      }).catch(() => {
      });
    }
    const X_PROFILE_VISIT_EVERY_MS = 8 * 60 * 1e3;
    async function xQueuedProfileDue() {
      try {
        const r = await chrome.storage.local.get("uc_x_last_profile_visit");
        return Date.now() - Number(r.uc_x_last_profile_visit || 0) >= X_PROFILE_VISIT_EVERY_MS;
      } catch (e) {
        return false;
      }
    }
    async function xMaybeVisitQueuedProfile(owner, cycle, { due = false } = {}) {
      if (!due && cycle % 3 !== 0) return false;
      const resp = await send({ type: "getXProfileTarget", owner: owner || "" }).catch(() => null);
      const target = resp && resp.target && resp.target.username;
      if (!target) return false;
      const handle = String(target).replace(/^@/, "");
      if (!/^[A-Za-z0-9_]{1,20}$/.test(handle)) return false;
      clog("info", `X \u2192 visiting queued @${handle} profile/media`, "x");
      try {
        await chrome.storage.local.set({ uc_x_last_profile_visit: Date.now() });
      } catch (e) {
      }
      await sleep(jitter(2500));
      location.href = "https://x.com/" + encodeURIComponent(handle);
      return true;
    }
    async function xMaybeVisitTweetDetail(posts, cycle) {
      if (cycle % 5 !== 0 || !Array.isArray(posts) || !posts.length) return false;
      const post = posts.find((p) => p && p.metadata && p.metadata.url) || posts[0];
      const url = post && post.metadata && post.metadata.url;
      if (!url || !/^https:\/\/(?:x|twitter)\.com\/[A-Za-z0-9_]{1,20}\/status\/\d+/i.test(url)) return false;
      clog("info", "X \u2192 opening tweet detail for full media pass", "x");
      await sleep(jitter(2500));
      location.href = url;
      return true;
    }
    const x = {
      id: "x",
      host: "x.com",
      label: "Twitter / X",
      entity() {
        const m = location.pathname.match(/^\/([^/?#]+)/);
        return m && !/^(home|explore|notifications|messages|i|search)$/.test(m[1]) ? m[1] : "timeline";
      },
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
            followersPath: new RegExp("^/" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/followers/?$", "i")
          },
          homeUrl: "https://x.com/home"
        })) return { targets: 1, saved: 0, discovered: 0 };
        const xOnProfileTarget = entity !== "timeline" && !xIsStatusPage();
        if (!forcedRecovery && entity === "timeline" && await xQueuedProfileDue() && await xMaybeVisitQueuedProfile(owner, cycle, { due: true })) {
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
        let feed = entity;
        if (/^\/home/.test(location.pathname)) {
          if (allowForYouFeedPass("x") && cycle % 4 === 0) feed = await xSelectTab("For you") ? "home/foryou" : "home";
          else feed = await xSelectTab("Following") ? "home/following" : "home";
        }
        clog("info", `X cycle on ${feed} \u2014 scrolling for tweets`, "x");
        const sink = makeSink();
        await reportBrowserRecoveryProbe("x", entity, { entity, feed });
        await autoScroll(forcedRecovery ? 4 : 12, 1400, forcedRecovery ? 900 : 1800, {
          maxPauseMs: forcedRecovery ? 1500 : 3500
        });
        if (entity !== "timeline") {
          const profile = scrapeXProfile(entity);
          if (profile) {
            sendSideEffect(
              { type: "profile", platform: "x", profile, owner: { username: owner } },
              "x",
              `X @${profile.username} profile write`,
              { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
            );
            clog("info", `X @${profile.username}: profile captured`, "x");
          }
        }
        const xposts = harvestXPosts(entity, feed);
        if (xposts.length) {
          sendSideEffect(
            { type: "posts", platform: "x", username: feed, posts: xposts },
            "x",
            `X ${feed} post write`,
            { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
          );
          clog("info", `X ${feed}: ${xposts.length} tweet(s) w/ counts`, "x");
        }
        xTweetRoots().forEach((art) => {
          if (xVerifiedBadge(art)) return;
          const ctx = xStatusContext(art);
          xCollectMediaFromRoot(art, sink, entity, ctx);
        });
        xCollectMediaFromRoot(document, sink, entity);
        const activeMediaRevisit = await currentBrowserMediaRevisit("x");
        if (activeMediaRevisit && activeMediaRevisit.content_id) {
          sink.items.forEach((it) => {
            it.meta = {
              ...it.meta || {},
              revisit_content_id: activeMediaRevisit.content_id,
              revisit_reason: activeMediaRevisit.reason || null
            };
          });
        }
        const xu = collectPermalinkAuthors(/^\/([A-Za-z0-9_]{1,20})\/status\//, /^(home|explore|search|messages|notifications|i|settings)$/, "x");
        if (xu.length) {
          sendSideEffect(
            { type: "users", platform: "x", context: "seen", users: xu },
            "x",
            "X seen-user write",
            { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
          );
        }
        const ingestPayload = {
          type: "ingest",
          platform: "x",
          username: entity,
          items: sink.items,
          record_empty: true,
          probe_reason: sink.items.length ? "media_candidates_found" : "no_dom_media_candidates",
          probe_meta: { feed, posts: xposts.length }
        };
        let ingestResponse = null;
        if (activeMediaRevisit && !forcedRecovery) {
          ingestResponse = await send(ingestPayload, { timeoutMs: 45e3 });
        } else if (sink.items.length === 0) {
          ingestResponse = await send(ingestPayload, { timeoutMs: forcedRecovery ? 12e3 : 25e3 }).catch((e) => {
            clog("warn", `X ${entity} empty media probe failed: ${e && e.message ? e.message : e}`, "x");
            return null;
          });
        } else {
          sendSideEffect(
            ingestPayload,
            "x",
            `X ${entity} media write`,
            { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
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
          profile: profileSeen ? 1 : 0
        };
        const hasProgress = xposts.length > 0 || sink.items.length > 0 || xu.length > 0 || profileSeen;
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
            await sleep(jitter(3e3));
            location.href = "https://x.com/" + encodeURIComponent(entity) + "/media";
          } else {
            if (hasProgress) {
              await xReportProfileTarget(entity, "success", null, owner);
              clog("info", `X @${entity}: media/profile pass complete`, "x");
            } else {
              await xReportProfileTarget(entity, "failed", "zero_content", owner);
              clog("warn", `X @${entity}: media tab produced no profile/media content; returning home`, "x");
            }
            await sleep(jitter(3e3));
            location.href = "https://x.com/home";
          }
          return { targets: 1, saved: sink.items.length, posts: xposts.length, discovered: xu.length };
        }
        if (!forcedRecovery && xIsStatusPage()) {
          await sleep(jitter(3e3));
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
      }
    };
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
    function harvestDom(entity, { imgRe, junkRe, platform }) {
      const sink = makeSink();
      const fbPhotoUpload = platform === "facebook" ? { browser_upload: true, browser_upload_only: true } : null;
      const exceedsPostEngagement = (node) => (platform === "facebook" || platform === "threads" || platform === "instagram") && postEngagementExceedsLimit(node && node.closest && node.closest('[data-pressable-container],[role="article"],article'));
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
              ...fbPhotoUpload || {},
              meta: {
                dom_asset_role: "image",
                post_url: domPostUrlForElement(im, platform)
              }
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
          (() => {
            try {
              return getComputedStyle(el).backgroundImage;
            } catch (e) {
              return "";
            }
          })()
        ];
        values.flatMap(urlsFromCssValue).forEach((u) => {
          if (u && imgRe.test(u) && !junkRe.test(u)) {
            sink.add({
              content_id: "bg_" + urlId(u),
              content_type: "photo",
              url: u,
              entity_name: entity,
              kind: "post",
              ...fbPhotoUpload || {},
              meta: { dom_asset_role: "background_image", post_url: domPostUrlForElement(el, platform) }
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
            ...fbPhotoUpload || {},
            meta: { dom_asset_role: "video_poster", post_url: domPostUrlForElement(v, platform) }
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
            meta: { dom_asset_role: "video", post_url: domPostUrlForElement(v, platform) }
          });
        });
      });
      return sink;
    }
    function harvestPermalinkPosts(linkRe, idFrom, platform = "") {
      const byId = /* @__PURE__ */ new Map();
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
        try {
          caption = (box && box.innerText || "").trim().slice(0, 2200);
        } catch (e) {
        }
        if (!caption) return;
        byId.set(pid, {
          platform_post_id: pid,
          caption,
          media_type: "post",
          hashtags: (caption.match(/#[\w.]+/g) || []).map((s) => s.slice(1)),
          mentions: (caption.match(/@[\w.]+/g) || []).map((s) => s.slice(1))
        });
      });
      return [...byId.values()];
    }
    function collectPermalinkAuthors(re, skip, platform = "") {
      const set = /* @__PURE__ */ new Set();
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
    const THREADS_IMG = { imgRe: /(cdninstagram|fbcdn)\.net/, junkRe: /s150x150|s320x320|profile_pic|rsrc\.php/ };
    async function threadsSelectFeed(want) {
      try {
        const other = want === "Following" ? "For you" : "Following";
        const find = (txt) => [...document.querySelectorAll('div[role="button"],a[role="link"],span,div')].find((e) => (e.textContent || "").trim() === txt && e.offsetParent !== null);
        let item = find(want);
        if (!item) {
          const opener = find(other);
          if (opener) {
            opener.click();
            await sleep(jitter(1200));
            item = find(want);
          }
        }
        if (item) {
          item.click();
          await sleep(jitter(2e3));
          return true;
        }
      } catch (e) {
      }
      return false;
    }
    const thNoAcct = () => new Set(lsGet("uc_th_noacct", "").split(",").filter(Boolean));
    function thMarkNoAcct(user) {
      const s = thNoAcct();
      s.add(user);
      let arr = [...s];
      if (arr.length > 1e3) arr = arr.slice(-1e3);
      lsSet("uc_th_noacct", arr.join(","));
    }
    function threadsProfileMissing() {
      try {
        const t = (document.body.innerText || "").toLowerCase();
        if (/isn['’]t available|page not found|sorry, this page|couldn['’]t find this account/.test(t)) return true;
      } catch (e) {
      }
      return false;
    }
    function pickThreadsNext(pool) {
      if (!pool || !pool.length) return null;
      const dead = thNoAcct();
      let seen = lsGet("uc_th_seen", "").split(",").filter(Boolean);
      let cand = pool.map((t) => t.username).find((u) => u && !seen.includes(u) && !dead.has(u));
      if (!cand) {
        seen = [];
        cand = pool.map((t) => t.username).find((u) => u && !dead.has(u));
      }
      if (!cand) return null;
      seen.push(cand);
      if (seen.length > 300) seen = seen.slice(-300);
      lsSet("uc_th_seen", seen.join(","));
      return cand;
    }
    const threads = {
      id: "threads",
      host: "www.threads.com",
      label: "Threads",
      entity() {
        const m = location.pathname.match(/^\/@([^/?#]+)/);
        return m ? m[1] : "feed";
      },
      // Scrape one Threads profile we navigated to (the IG→Threads reverse direction).
      async _scrapeProfile(user, forcedRecovery = false) {
        clog("info", `Threads profile @${user} \u2014 scraping (IG-known real account)`, "threads");
        await reportBrowserRecoveryProbe("threads", user, { mode: "profile" });
        await autoScroll(forcedRecovery ? 4 : 8, 1400, forcedRecovery ? 900 : 1800, {
          maxPauseMs: forcedRecovery ? 1500 : 3500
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
          probe_meta: { posts: posts.length, mode: "profile" }
        };
        const ingestResponse = forcedRecovery ? (sendSideEffect(
          ingestPayload,
          "threads",
          `Threads @${user} forced media write`,
          { timeoutMs: 12e3 }
        ), null) : await send(ingestPayload);
        if (activeMediaRevisit && !forcedRecovery) {
          await finishBrowserMediaRevisit("threads", activeMediaRevisit, ingestResponse, sink.items.length, user);
        }
        if (posts.length) {
          const postsPayload = { type: "posts", platform: "threads", username: user, posts };
          if (forcedRecovery) {
            sendSideEffect(postsPayload, "threads", `Threads @${user} forced post write`, { timeoutMs: 12e3 });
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
            followersPath: new RegExp("^/@" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/followers/?$", "i")
          },
          homeUrl: "https://www.threads.com/"
        })) return { targets: 1, saved: 0, posts: 0, discovered: 0 };
        const mediaRevisit = forcedRecovery ? null : await maybeStartBrowserMediaRevisit("threads", owner);
        if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, posts: 0, discovered: 0 };
        if (/^\/@/.test(location.pathname)) {
          const user = this.entity();
          if (threadsProfileMissing()) {
            const activeMediaRevisit2 = await currentBrowserMediaRevisit("threads");
            if (activeMediaRevisit2) {
              await finishBrowserMediaRevisit("threads", activeMediaRevisit2, null, 0, user);
            }
            thMarkNoAcct(user);
            clog("info", `Threads @${user}: no Threads account \u2014 blacklisted from reverse rotation`, "threads");
          } else {
            const r = await this._scrapeProfile(user, forcedRecovery);
            lsSet("uc_th_target", "");
            await sleep(jitter(4e3));
            location.href = "https://www.threads.com/";
            return { targets: 1, saved: r.saved, posts: r.posts, discovered: 0 };
          }
          lsSet("uc_th_target", "");
          await sleep(jitter(2500));
          location.href = "https://www.threads.com/";
          return { targets: 1, saved: 0, posts: 0, discovered: 0 };
        }
        const c = lsBump("uc_th_cyc");
        const feed = allowForYouFeedPass("threads") && c % 4 === 0 ? await threadsSelectFeed("For you") ? "foryou" : "feed" : await threadsSelectFeed("Following") ? "following" : "feed";
        clog("info", `Threads cycle on ${feed} \u2014 scrolling`, "threads");
        await reportBrowserRecoveryProbe("threads", feed, { mode: "feed", feed });
        await autoScroll(forcedRecovery ? 4 : 10, 1400, forcedRecovery ? 900 : 1800, {
          maxPauseMs: forcedRecovery ? 1500 : 3500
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
          probe_meta: { posts: posts.length, authors: authors.length, feed }
        };
        const ingestResponse = forcedRecovery ? (sendSideEffect(
          ingestPayload,
          "threads",
          `Threads ${feed} forced media write`,
          { timeoutMs: 12e3 }
        ), null) : await send(ingestPayload);
        if (activeMediaRevisit && !forcedRecovery) {
          await finishBrowserMediaRevisit("threads", activeMediaRevisit, ingestResponse, sink.items.length, feed);
        }
        if (posts.length) {
          const postsPayload = { type: "posts", platform: "threads", username: feed, posts };
          if (forcedRecovery) {
            sendSideEffect(postsPayload, "threads", `Threads ${feed} forced post write`, { timeoutMs: 12e3 });
          } else {
            await send(postsPayload);
          }
          clog("info", `Threads ${feed}: ${posts.length} post(s)`, "threads");
        }
        if (authors.length) {
          const usersPayload = { type: "users", platform: "threads", context: feed, users: authors };
          if (forcedRecovery) {
            sendSideEffect(usersPayload, "threads", `Threads ${feed} forced user write`, { timeoutMs: 12e3 });
          } else {
            await send(usersPayload);
          }
        }
        if (!forcedRecovery && c % 3 === 0) {
          try {
            const resp = await send({ type: "getTargets", platform: "threads" }) || [];
            const pool = (Array.isArray(resp) ? resp : resp.targets || []).map((t) => typeof t === "string" ? { username: t } : t).filter((t) => t && t.username);
            const next = pickThreadsNext(pool);
            if (next) {
              lsSet("uc_th_target", next);
              clog("info", `Threads \u2192 visiting IG-known @${next} (reverse cross-pollination)`, "threads");
              await sleep(jitter(3e3));
              location.href = "https://www.threads.com/@" + next;
            }
          } catch (e) {
          }
        }
        return { targets: 1, saved: sink.items.length, posts: posts.length, discovered: authors.length };
      }
    };
    const FB_WALK_EVERY = 4;
    const FB_RESERVED_PATHS = /* @__PURE__ */ new Set(["privacy", "business", "onthisday", "settings", "careers", "recover", "commerce", "photo", "photos", "birthday", "help", "ads", "adchoices", "policies", "policy", "login", "logout", "marketplace", "watch", "gaming", "events", "groups", "friends", "notifications", "messages", "reels", "bookmarks", "stories", "pages", "memories", "saved", "fundraisers", "jobs", "live", "games", "legal", "terms", "about", "hashtag", "search", "people", "sharer", "dialog", "plugins", "media", "video", "videos", "places", "offers", "weather", "community", "checkpoint", "security", "support", "feeds", "latest", "story", "permalink", "profile", "home", "share", "reel", "composer", "notes", "pay", "shops", "news", "climatescienceinfo", "coronavirus_info", "l.php", "lite", "mobile", "developers", "brand", "facebook", "meta", "instagram", "messenger", "whatsapp"]);
    async function fbWalkGet(key, dflt) {
      try {
        const r = await chrome.storage.local.get(key);
        return r[key] ?? dflt;
      } catch (e) {
        return dflt;
      }
    }
    async function fbWalkSet(key, value) {
      try {
        await chrome.storage.local.set({ [key]: value });
      } catch (e) {
      }
    }
    async function facebookMaybeWalk(entity, isFeed, forcedRecovery) {
      try {
        if (!isFeed) {
          await fbWalkSet("uc_fb_walk_target", "");
          clog("info", `Facebook walk: ${entity} captured, back to feed`, "facebook");
          await sleep(jitter(4e3));
          location.href = "https://www.facebook.com/";
          return true;
        }
        if (!isFeed || forcedRecovery) return false;
        const n = Number(await fbWalkGet("uc_fb_walk_n", 0)) + 1;
        await fbWalkSet("uc_fb_walk_n", n);
        if (n % FB_WALK_EVERY !== 0) return false;
        const resp = await send({ type: "getTargets", platform: "facebook" }) || [];
        const pool = (Array.isArray(resp) ? resp : resp.targets || []).map((t) => typeof t === "string" ? { username: t } : t).filter((t) => t && /^[A-Za-z0-9.]{5,40}$/.test(t.username || "") && !FB_RESERVED_PATHS.has(String(t.username).toLowerCase()));
        let seen = String(await fbWalkGet("uc_fb_walk_seen", "")).split(",").filter(Boolean);
        let next = pool.map((t) => t.username).find((u) => !seen.includes(u));
        if (!next) {
          seen = [];
          next = pool.length ? pool[0].username : null;
        }
        if (!next) return false;
        seen.push(next);
        await fbWalkSet("uc_fb_walk_seen", seen.slice(-300).join(","));
        await fbWalkSet("uc_fb_walk_target", next);
        clog("info", `Facebook walk \u2192 visiting ${next} for its profile`, "facebook");
        await sleep(jitter(3e3));
        location.href = "https://www.facebook.com/" + encodeURIComponent(next);
        return true;
      } catch (e) {
        return false;
      }
    }
    function facebookHandleFromLocation() {
      try {
        if (/^\/profile\.php/i.test(location.pathname)) {
          return new URLSearchParams(location.search).get("id") || "profile.php";
        }
        const m = location.pathname.match(/^\/([^/?#]+)/);
        return m ? m[1] : "feed";
      } catch (e) {
        return "feed";
      }
    }
    function scrapeFacebookProfile(entity, person) {
      if (!entity || entity === "feed") return null;
      const path = location.pathname;
      const isProfilePath = /\/profile\.php/i.test(path) || /^\/[A-Za-z0-9.]+\/?$/.test(path);
      if (!isProfilePath) return null;
      const body = document.body ? document.body.innerText || "" : "";
      const name = textOf("h1") || null;
      const followers = compactCount((body.match(/([\d,.]+\s*[KMB]?)\s+followers/i) || [])[1]);
      const friends = compactCount((body.match(/([\d,.]+\s*[KMB]?)\s+friends/i) || [])[1]);
      const avatar = [...document.querySelectorAll("image, img")].map((im) => im.href && im.href.baseVal || im.currentSrc || im.src).find((u) => u && /fbcdn\.net/.test(u) && !/emoji|rsrc\.php|static/i.test(u)) || null;
      return {
        platform_user_id: entity,
        username: entity,
        display_name: name,
        followers_count: followers,
        friends_count: friends,
        is_person: Boolean(person),
        profile_pic_url: avatar,
        metadata: { source: "facebook_dom_profile", url: location.href, limited: !name && !person }
      };
    }
    function facebookPostIdFromHref(href) {
      const s = String(href || "").replace(/^https?:\/\/(?:www\.)?facebook\.com/i, "").split("#")[0];
      const patterns = [
        /\/posts\/(pfbid[\w]+|\d{6,})/i,
        /\/photos\/(?:[^/?#]+\/)?(?:a\.\d+\/)?(?:\d+\/)?(pfbid[\w]+|\d{6,})/i,
        /\/videos\/(pfbid[\w]+|\d{6,})/i,
        /[?&]story_fbid=(pfbid[\w]+|\d{6,})/i,
        /\/permalink\.php\?(?:[^#]*&)?story_fbid=(pfbid[\w]+|\d{6,})/i,
        /\/share\/(?:p|v|r)\/([^/?#]+)/i
      ];
      for (const re of patterns) {
        const m = s.match(re);
        if (m && m[1]) return m[1];
      }
      return "";
    }
    function facebookAuthorFromArticle(art, fallback) {
      try {
        const link = [...art.querySelectorAll("a[href]")].map((a) => {
          const raw = a.getAttribute("href") || "";
          let url;
          try {
            url = new URL(raw, location.origin);
          } catch (e) {
            return null;
          }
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
        }).find((name) => name && !/^(home|watch|marketplace|groups|friends|notifications|messages|reels|events|gaming|bookmarks|stories|pages|story|permalink|profile|sharer|login|policies|active|reel|photo|video|videos|posts)$/i.test(name));
        return link || fallback || null;
      } catch (e) {
        return fallback || null;
      }
    }
    function harvestFacebookPosts(entity) {
      const byId = /* @__PURE__ */ new Map();
      document.querySelectorAll('[role="article"], [data-pagelet*="FeedUnit"]').forEach((art) => {
        try {
          if (art.closest && art.closest('[aria-label*="Stories" i]')) return;
          const text = String(art.innerText || "").replace(/\s+/g, " ").trim();
          if (text.length < 30) return;
          if (/^(what['’]?s on your mind|create story|add to your post|stories|reels)\b/i.test(text)) return;
          if (postEngagementExceedsLimit(art)) return;
          const hrefs = [...art.querySelectorAll("a[href]")].map((a) => a.getAttribute("href") || "").filter((h) => !/\/stories\//i.test(h));
          const linkId = hrefs.map(facebookPostIdFromHref).find(Boolean);
          const pid = linkId || "fbdom_" + urlId(`${entity}|${location.pathname}|${text.slice(0, 800)}`);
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
              synthetic_id: !linkId
            }
          });
        } catch (e) {
        }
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
          ...counts || {}
        }
      }).catch(() => null);
    }
    const facebook = {
      id: "facebook",
      host: "www.facebook.com",
      label: "Facebook",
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
        const txt = (document.body.innerText || "").slice(0, 2e4);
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
          await sleep(jitter(2500));
          const pageProfile = !this._isPerson() ? scrapeFacebookProfile(entity, false) : null;
          if (pageProfile && pageProfile.display_name) {
            sendSideEffect({ type: "profile", platform: "facebook", profile: pageProfile }, "facebook", `Facebook ${entity} non-person profile write`);
          }
          await facebookReportPageHealth("healthy", "facebook_non_person_skipped", { entity, person: false });
          if (!await facebookMaybeWalk(entity, isFeed, false)) {
            clog("info", `Facebook: non-person surface ${entity}, returning to feed`, "facebook");
            await sleep(jitter(3e3));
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
          const populatedArticles = [...document.querySelectorAll('[role="article"], [data-pagelet*="FeedUnit"]')].filter((el) => (el.innerText || "").trim().length >= 30).length;
          if (populatedArticles === 0) {
            window.scrollTo(0, 0);
            await sleep(jitter(1500));
          }
        }
        await autoScroll(forcedRecovery ? 4 : 7, 1400, forcedRecovery ? 900 : 1800, {
          maxPauseMs: forcedRecovery ? 1500 : 3500
        });
        let saved = 0;
        const profile = scrapeFacebookProfile(entity, person);
        const sink = harvestDom(entity, { imgRe: /fbcdn\.net/, junkRe: /rsrc\.php|emoji|static|\/s\d+x\d+\/|profile|sprite/, platform: "facebook" });
        const activeMediaRevisit = await currentBrowserMediaRevisit("facebook");
        markBrowserMediaRevisitItems("facebook", sink, activeMediaRevisit);
        const posts = harvestFacebookPosts(entity);
        if (person) posts.forEach((p) => {
          if (!p.author_username) p.author_username = entity;
        });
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
          probe_meta: { posts: posts.length, users: fu.length, person }
        }, { timeoutMs: forcedRecovery ? 3e4 : 45e3 });
        if (sink.items.length) saved = sink.items.length;
        if (activeMediaRevisit) {
          await finishBrowserMediaRevisit("facebook", activeMediaRevisit, ingestResponse, sink.items.length, entity);
        }
        if (profile) {
          sendSideEffect(
            { type: "profile", platform: "facebook", profile },
            "facebook",
            `Facebook ${entity} profile write`,
            { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
          );
          clog("info", `Facebook ${entity}: profile captured (person=${person})`, "facebook");
        }
        if (posts.length) {
          sendSideEffect(
            { type: "posts", platform: "facebook", username: entity, posts },
            "facebook",
            `Facebook ${entity} post write`,
            { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
          );
        }
        if (fu.length) {
          sendSideEffect(
            { type: "users", platform: "facebook", context: "seen", users: fu },
            "facebook",
            "Facebook seen-user write",
            { timeoutMs: forcedRecovery ? 12e3 : 25e3 }
          );
        }
        const progressCounts = {
          entity,
          person,
          posts: posts.length,
          media_candidates: sink.items.length,
          users: fu.length,
          profile: profile ? 1 : 0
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
      }
    };
    const STRAVA_ROUTE_NAV_MIN_MS = 4 * 60 * 1e3;
    const STRAVA_ROUTE_NAV_MAX_WAIT_MS = 10 * 60 * 1e3;
    const STRAVA_ROUTE_VISIT_TTL_MS = 6 * 60 * 60 * 1e3;
    const STRAVA_STREAM_SEEN_TTL_MS = 10 * 60 * 1e3;
    const STRAVA_STREAM_ATTEMPT_TTL_MS = 12 * 60 * 1e3;
    function stravaActivityIdFromLocation() {
      const m = location.pathname.match(/^\/activities\/(\d+)(?:[/?#]|$)/);
      return m ? m[1] : "";
    }
    function stravaLoggedInOwner() {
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
    async function stravaQueueNext(excludeId = "") {
      const q = await send({
        type: "getStravaRouteQueue",
        limit: 2,
        owner: stravaLoggedInOwner()
      }).catch(() => null);
      if (!q || q.ok === false) return { queue: q, item: null };
      const items = Array.isArray(q.items) ? q.items : [];
      const item = items.find((it) => String(it.platform_activity_id || "") !== String(excludeId || "")) || null;
      return { queue: q, item };
    }
    function stravaStreamSeenKey(activityId) {
      return "uc_strava_stream_seen_" + String(activityId || "");
    }
    function stravaStreamAttemptKey(activityId) {
      return "uc_strava_stream_attempt_" + String(activityId || "");
    }
    function markStravaStreamAttempted(activityId) {
      if (!activityId) return;
      lsSet(stravaStreamAttemptKey(activityId), String(Date.now()));
    }
    function markStravaStreamSeen(activityId) {
      if (!activityId) return;
      markStravaStreamAttempted(activityId);
      lsSet(stravaStreamSeenKey(activityId), String(Date.now()));
    }
    function stravaStreamRecentlySeen(activityId) {
      const seenAt = lsNum(stravaStreamSeenKey(activityId));
      return seenAt && Date.now() - seenAt < STRAVA_STREAM_SEEN_TTL_MS;
    }
    function stravaStreamRecentlyAttempted(activityId) {
      const attemptedAt = lsNum(stravaStreamAttemptKey(activityId));
      return attemptedAt && Date.now() - attemptedAt < STRAVA_STREAM_ATTEMPT_TTL_MS;
    }
    function stravaStreamPointCount(streams) {
      try {
        if (Array.isArray(streams)) {
          const row = streams.find((s) => s && (s.type === "latlng" || s.name === "latlng" || s.key === "latlng"));
          return Array.isArray(row && row.data) ? row.data.length : 0;
        }
        const raw = streams && streams.latlng;
        if (Array.isArray(raw)) return raw.length;
        if (raw && Array.isArray(raw.data)) return raw.data.length;
      } catch (e) {
      }
      return 0;
    }
    async function captureStravaStreamsDirect(activityId) {
      if (!activityId || stravaStreamRecentlySeen(activityId) || stravaStreamRecentlyAttempted(activityId)) return false;
      const qs = [
        "latlng",
        "time",
        "altitude",
        "distance",
        "heartrate",
        "cadence",
        "watts",
        "velocity_smooth",
        "grade_smooth"
      ].map((s) => "stream_types%5B%5D=" + encodeURIComponent(s)).join("&");
      const requestUrl = `/activities/${encodeURIComponent(activityId)}/streams?${qs}`;
      try {
        const resp = await fetch(requestUrl, {
          credentials: "include",
          cache: "no-store",
          headers: { "X-Requested-With": "XMLHttpRequest" }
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
            point_count: 0
          }).catch(() => {
          });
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
            point_count: pointCount
          }).catch(() => {
          });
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
          point_count: pointCount
        });
        clog("info", `activity ${activityId}: route ${pointCount} point(s) captured`, "strava");
        return true;
      } catch (e) {
        markStravaStreamAttempted(activityId);
        clog("warn", `activity ${activityId}: route stream fetch failed`, "strava");
        return false;
      }
    }
    const strava = {
      id: "strava",
      host: "www.strava.com",
      label: "Strava",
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
          status: "page_loaded"
        }).catch(() => {
        });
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
          "#map"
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
          await hsleep(22e3);
          if (!stravaStreamRecentlySeen(activityId)) {
            await captureStravaStreamsDirect(activityId);
            await hsleep(2500);
          }
        }
        const waitMs = this.nextAllowedAt() - Date.now();
        if (waitMs > 0) {
          clog("info", `route queue paused ${(waitMs / 6e4).toFixed(1)}m before next activity`, "strava");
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
          status: "navigate"
        }).catch(() => {
        });
        clog("info", `opening route candidate ${item.platform_activity_id} (${item.athlete_name || "unknown"})`, "strava");
        await hsleep(2e3);
        location.href = item.activity_url;
        return { targets: 1, saved: 0, discovered: 0 };
      }
    };
    async function nativeScrapeCycle(platform) {
      const stateResponse = await send({ type: "getNativeScrapeState", platform }, { retries: 1, timeoutMs: 1e4 }).catch(() => null);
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
          items
        }, { retries: 1, timeoutMs: 3e4 }).catch(() => null);
        await send({ type: "clearNativeScrapeState" }, { retries: 0, timeoutMs: 5e3 }).catch(() => null);
        if (result && result.ok) {
          targets += items.length;
          saved += Object.values(result.accepted || {}).reduce((sum, count) => sum + Number(count || 0), 0);
        }
      } else {
        const nextResponse2 = await send({ type: "getNativeScrapeTarget", platform }, { retries: 1, timeoutMs: 12e3 }).catch(() => null);
        const target = nextResponse2 && nextResponse2.target ? nextResponse2.target : null;
        if (!target || !target.target_url) {
          const airbnbSeedPage = platform === "airbnb" && (isAirbnbWishlistPage(location.href) || isAirbnbHomePage(location.href));
          if (airbnbSeedPage) {
            const wishlistPage = isAirbnbWishlistPage(location.href);
            const captureKey = wishlistPage ? "uc_airbnb_wishlist_last_capture_at" : "uc_airbnb_homepage_last_capture_at";
            const lastCaptureAt = lsNum(captureKey);
            if (Date.now() - lastCaptureAt < 15 * 60 * 1e3) {
              return { targets, saved, discovered: 0 };
            }
            const items = extractNativePageItems(platform, document, location.href).filter((item) => item.type === "listing");
            if (!items.length) return { targets, saved, discovered: 0 };
            const result = await send({
              type: "nativeScrape",
              platform,
              page_url: location.href,
              status: "success",
              items
            }, { retries: 1, timeoutMs: 3e4 }).catch(() => null);
            if (result && result.ok) {
              lsSet(captureKey, String(Date.now()));
              targets += items.length;
              saved += Number((result.accepted || {}).listing || 0);
              const source = wishlistPage ? "Wishlist" : "homepage";
              clog("info", `Airbnb ${source} captured ${saved} listing candidate(s)`, "airbnb");
            }
            return { targets, saved, discovered: 0 };
          }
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
            items
          }, { retries: 1, timeoutMs: 3e4 }).catch(() => null);
          await send({ type: "clearNativeScrapeState" }, { retries: 0, timeoutMs: 5e3 }).catch(() => null);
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
      const nextResponse = await send({ type: "getNativeScrapeTarget", platform }, { retries: 1, timeoutMs: 12e3 }).catch(() => null);
      const next = nextResponse && nextResponse.target ? nextResponse.target : null;
      if (next && next.target_url && !nativePageMatchesTarget(platform, location.href, String(next.target_url))) {
        await hsleep(2500);
        location.href = String(next.target_url);
        return { targets: targets + 1, saved, discovered: 0 };
      }
      return { targets, saved, discovered: 0 };
    }
    const pinterest = {
      id: "pinterest",
      host: "pinterest.com",
      label: "Pinterest",
      async runCycle() {
        return nativeScrapeCycle("pinterest");
      }
    };
    const snapchat = {
      id: "snapchat",
      host: "snapchat.com",
      label: "Snapchat",
      async runCycle() {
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
              metadata: { source: "snapchat_public_profile_dom_canary", page_url: location.href }
            }
          }, "snapchat", `Snapchat @${match[1]} profile canary`, { timeoutMs: 12e3 });
        }
        return nativeScrapeCycle("snapchat");
      }
    };
    const airbnb = {
      id: "airbnb",
      host: "airbnb.com",
      aliasHosts: ["airbnb.com.sg", "airbnb.co.uk", "airbnb.co.kr"],
      label: "Airbnb",
      async runCycle() {
        return nativeScrapeCycle("airbnb");
      }
    };
    const PLATFORMS = [instagram, tiktok, lemon8, x, threads, facebook, strava, pinterest, snapchat, airbnb];
    function currentPlatform() {
      const host = location.hostname;
      if (host === "twitter.com" || host.endsWith(".twitter.com")) return x;
      return PLATFORMS.find((p) => [p.host, ...p.aliasHosts || []].filter(Boolean).some((candidate) => host === candidate || host.endsWith("." + candidate))) || null;
    }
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
    const LOOP_STALE_MS = 8 * 60 * 1e3;
    const LOOP_STALE_MS_BY_PLATFORM = {
      x: 4 * 60 * 1e3,
      facebook: 4 * 60 * 1e3,
      tiktok: 5 * 60 * 1e3,
      lemon8: 5 * 60 * 1e3,
      threads: 5 * 60 * 1e3,
      strava: 6 * 60 * 1e3,
      pinterest: 15 * 60 * 1e3,
      snapchat: 15 * 60 * 1e3,
      airbnb: 15 * 60 * 1e3
    };
    const ONE_SHOT_STALE_MS = 8 * 60 * 1e3;
    const ONE_SHOT_STALE_MS_BY_PLATFORM = {
      x: 3 * 60 * 1e3,
      facebook: 3 * 60 * 1e3,
      tiktok: 4 * 60 * 1e3,
      lemon8: 4 * 60 * 1e3,
      threads: 4 * 60 * 1e3,
      strava: 5 * 60 * 1e3
    };
    const ONE_SHOT_TIMEOUT_MS_BY_PLATFORM = {
      instagram: 10 * 60 * 1e3,
      strava: 5 * 60 * 1e3,
      tiktok: 4 * 60 * 1e3,
      lemon8: 4 * 60 * 1e3,
      threads: 4 * 60 * 1e3,
      x: 3 * 60 * 1e3,
      facebook: 5 * 60 * 1e3
    };
    const LOOP_CYCLE_TIMEOUT_MS_BY_PLATFORM = {
      instagram: 12 * 60 * 1e3,
      strava: 6 * 60 * 1e3,
      tiktok: 5 * 60 * 1e3,
      lemon8: 5 * 60 * 1e3,
      threads: 5 * 60 * 1e3,
      x: 4 * 60 * 1e3,
      facebook: 7 * 60 * 1e3
    };
    const TIMEOUT_RELOAD_STREAK_BY_PLATFORM = {
      instagram: 2,
      strava: 2,
      tiktok: 1,
      lemon8: 2,
      threads: 1,
      x: 1,
      facebook: 1
    };
    function oneShotTimeoutMs(platformId) {
      return ONE_SHOT_TIMEOUT_MS_BY_PLATFORM[platformId] || 4 * 60 * 1e3;
    }
    function loopCycleTimeoutMs(platformId) {
      return LOOP_CYCLE_TIMEOUT_MS_BY_PLATFORM[platformId] || 6 * 60 * 1e3;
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
      return Math.max(loopCycleTimeoutMs(platformId), oneShotTimeoutMs(platformId)) + 60 * 1e3;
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
    function deferBrowserMediaRevisitForForcedRecovery(platform) {
      if (!ONE_SHOT_RUNNING) return false;
      if (!BROWSER_MEDIA_REVISIT_PLATFORMS.has(platform)) return false;
      return /browser_content_stale|manual|stale/i.test(ONE_SHOT_REASON || "");
    }
    function scheduleOneShotReload(p, reason) {
      if (!p) return;
      setTimeout(() => {
        try {
          clog("warn", `${p.label} forced pass ${reason}; reloading tab`, p.label);
          location.reload();
        } catch (e) {
        }
      }, 800 + Math.random() * 1600);
    }
    const PASS_REST_MS = 18e4;
    const PASS_REST_MS_BY_PLATFORM = {
      instagram: 18e4,
      tiktok: 18e4,
      lemon8: 6e4,
      threads: 12e4,
      x: 12e4,
      facebook: 12e4,
      strava: 9e4,
      pinterest: 24e4,
      snapchat: 3e5,
      airbnb: 3e5
    };
    function passRestMs(platformId) {
      return PASS_REST_MS_BY_PLATFORM[platformId] || PASS_REST_MS;
    }
    async function browserPacingProfile(platformId) {
      const account = cooldownIdentity2(platformId);
      const profile = await send({ type: "browserPacing", platform: platformId, account }, { retries: 0, timeoutMs: 7e3 }).catch(() => null);
      return profile && profile.mode ? profile : { mode: "near_live_polling", volume_profile: "normal" };
    }
    function pacingCycleRestMs(platformId, pacing) {
      const fallback = passRestMs(platformId);
      const minimum = Number(pacing && pacing.cycle_rest_min_ms);
      const maximum = Number(pacing && pacing.cycle_rest_max_ms);
      if (Number.isFinite(minimum) && Number.isFinite(maximum) && minimum >= 3e4 && maximum >= minimum) {
        return Math.round(minimum + Math.random() * (maximum - minimum));
      }
      return human(fallback);
    }
    function restrictedInstagramObservationDelayMs() {
      return (90 + Math.floor(Math.random() * 61)) * 60 * 1e3;
    }
    async function observeRestrictedInstagramFollowingFeed() {
      if (!/^\/$/.test(location.pathname || "/")) {
        return { targets: 0, saved: 0, discovered: 0, restricted_observation: false, account: instagramLoggedInOwner() || "" };
      }
      const owner = instagramLoggedInOwner() || "following-feed";
      const articles = document.querySelectorAll("article").length;
      await send({
        type: "ingest",
        platform: "instagram",
        username: owner,
        items: [],
        record_empty: true,
        probe_reason: "restricted_following_feed_dom_observation",
        probe_meta: { article_count: articles, path: location.pathname || "/" }
      }, { retries: 0, timeoutMs: 12e3 }).catch(() => {
      });
      return { targets: 0, saved: 0, discovered: 0, restricted_observation: true, account: owner };
    }
    const SILENT_ZERO_STREAK = {};
    function isPopulatedFeed(platformId) {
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
      } catch (_) {
      }
      return false;
    }
    async function mainLoop() {
      const p = currentPlatform();
      if (!p) return;
      if (!ucContentScriptCurrent()) return;
      if (LOOP_RUNNING) return;
      LOOP_RUNNING = true;
      LOOP_STARTED_AT = Date.now();
      markLoopProgress();
      clog("info", `${p.label} loop started \u2014 continuous & human-paced (no fixed timer)`, p.label);
      await send({ type: "loopStatus", platform: p.id, label: p.label, running: true, url: location.href }).catch(() => {
      });
      try {
        while (LOOP_RUNNING && ucContentScriptCurrent()) {
          let pacing = { mode: "near_live_polling", volume_profile: "normal" };
          try {
            pacing = await browserPacingProfile(p.id);
            if (pacing.mode === "manually_paused") {
              markLoopProgress();
              await reportForcedCycleHealth(p, "manual_pause", "manual_pause", { volume_profile: "manual" });
              await sleep(6e4);
              continue;
            }
            if ((pacing.mode === "restricted" || pacing.mode === "recovery_exit") && p.id === "instagram") {
              markLoopProgress();
              const stats2 = await observeRestrictedInstagramFollowingFeed();
              if (pacing.mode === "recovery_exit" && stats2.restricted_observation) {
                await send({ type: "recoveryCleanPass", platform: "instagram", account: stats2.account }, { retries: 0, timeoutMs: 12e3 }).catch(() => {
                });
              }
              await send({ type: "cycleReport", platform: p.label, ...stats2 }).catch(() => {
              });
              await sleep(restrictedInstagramObservationDelayMs());
              continue;
            }
            if (pacing.mode === "cooldown") {
              markLoopProgress();
              await reportForcedCycleHealth(p, "provider_cooldown", "provider_cooldown", { volume_profile: "cooldown" });
              await sleep(Math.max(3e4, Number(pacing.cooldown_rest_ms) || Math.min(passRestMs(p.id), 3e5)));
              continue;
            }
            const leftMs = wallLeftMs(p.id);
            if (leftMs > 0) {
              markLoopProgress();
              const now = Date.now();
              if (!LAST_WALL_LOG_AT[p.id] || now - LAST_WALL_LOG_AT[p.id] > WALL_LOG_GAP_MS) {
                LAST_WALL_LOG_AT[p.id] = now;
                clog("warn", `${p.label} cooldown active for ${Math.ceil(leftMs / 6e4)}m; pausing this tab`, p.label);
              }
              await sleep(Math.min(leftMs, human(Math.min(passRestMs(p.id), 3e5))));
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
              try {
                sendSideEffect(
                  {
                    type: "ingest",
                    platform: p.id,
                    username: p.entity ? p.entity() || "feed" : "feed",
                    items: [],
                    record_empty: true,
                    probe_reason: "recoverable_error_shell",
                    probe_meta: {
                      shell_reason: shell.reason,
                      content_counts: shell.content_counts || null,
                      url: location.href,
                      clicked_retry: !!clicked
                    }
                  },
                  p.id,
                  `${p.label} shell probe`,
                  { timeoutMs: 8e3 }
                );
              } catch (_) {
              }
              const delay = Number(recovery && recovery.delay_ms || passRestMs(p.id));
              await sleep(clicked ? human(12e3) : human(Math.max(3e4, Math.min(delay, 3e5))));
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
                  scrape_pass_forced_clear: true
                });
                forceClearScrapePass();
                scheduleOneShotReload(p, `scrape pass stuck ${Math.ceil(ageMs / 6e4)}m`);
                await sleep(human(3e4));
              } else {
                await reportForcedCycleHealth(p, "scrape_pass_already_running", SCRAPE_PASS_REASON || "loop", {
                  scrape_pass_age_ms: ageMs,
                  stale_after_ms: staleMs
                });
                await sleep(human(45e3));
              }
              continue;
            }
            const timeoutMs = loopCycleTimeoutMs(p.id);
            const cyclePromise = startScrapePass(p, "loop");
            if (!cyclePromise) continue;
            const stats = await withDeadline(
              cyclePromise,
              // one pass: IG = a few profiles; others = scrape current page
              timeoutMs,
              `${p.label} loop scrape pass timed out after ${Math.ceil(timeoutMs / 6e4)}m`,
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
              const silentZeroActive2 = (SILENT_ZERO_STREAK[p.id] || 0) >= 3;
              await send({
                type: "cycleReport",
                platform: p.label,
                ...stats,
                zero_candidate_streak: SILENT_ZERO_STREAK[p.id] || 0,
                health_status: silentZeroActive2 ? "browser_content_silent_zero" : void 0,
                health_reason: silentZeroActive2 ? `silent_zero_candidates: 0 items extracted over ${SILENT_ZERO_STREAK[p.id]} consecutive cycles on populated feed` : void 0
              }).catch(() => {
              });
            }
          } catch (e) {
            if (e instanceof WallError) {
              const mins = await applyThrottleWall(p.id, "generic-wall");
              clog("warn", `${p.label} hit a throttle/login wall \u2014 sleeping ${mins}m (persisted, survives refresh)`, p.label);
              await sleep(mins * 6e4);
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
                scrape_pass_forced_clear: true
              });
              if (LOOP_TIMEOUT_STREAK >= reloadAfter) {
                scheduleOneShotReload(p, `loop scrape timed out ${LOOP_TIMEOUT_STREAK}x`);
              } else {
                clog("warn", `${p.label} loop timeout ${LOOP_TIMEOUT_STREAK}/${reloadAfter}; backing off without reload`, p.label);
              }
            }
            await sleep(human(e && e.name === "UCLoopCycleTimeout" ? Math.min(passRestMs(p.id) * 2, 6e5) : 6e4));
          }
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
            zero_candidate_streak: SILENT_ZERO_STREAK[p.id] || 0
          }).catch(() => {
          });
          await sleep(pacingCycleRestMs(p.id, pacing));
        }
      } finally {
        LOOP_RUNNING = false;
        LOOP_STARTED_AT = 0;
        LOOP_LAST_PROGRESS_AT = 0;
        await send({ type: "loopStatus", platform: p.id, label: p.label, running: false, url: location.href }).catch(() => {
        });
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
        ...extra
      }).catch(() => null);
    }
    async function runOneShotCycle(reason) {
      const p = currentPlatform();
      if (!p) return;
      if (ONE_SHOT_RUNNING) {
        const staleMs = oneShotStaleMs(p.id);
        const ageMs = ONE_SHOT_STARTED_AT ? Date.now() - ONE_SHOT_STARTED_AT : staleMs + 1;
        if (ageMs > staleMs) {
          clog("warn", `${p.label} forced pass appears stuck for ${Math.ceil(ageMs / 6e4)}m; reloading tab`, p.label);
          await reportForcedCycleHealth(p, "forced_cycle_stale_reloading", "stale_one_shot", {
            one_shot_age_ms: ageMs,
            stale_after_ms: staleMs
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
          stale_after_ms: staleMs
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
            scrape_pass_forced_clear: true
          });
          forceClearScrapePass();
          scheduleOneShotReload(p, "stale scrape pass");
          return;
        }
        await reportForcedCycleHealth(p, "forced_cycle_deferred", "scrape_pass_running", {
          scrape_pass_age_ms: ageMs,
          stale_after_ms: staleMs
        });
        return;
      }
      ONE_SHOT_RUNNING = true;
      ONE_SHOT_STARTED_AT = Date.now();
      ONE_SHOT_REASON = reason || "manual";
      clog("warn", `${p.label} forced one scrape pass (${reason || "manual"})`, p.label);
      await reportForcedCycleHealth(p, "forced_cycle_started", reason || "manual");
      await send({ type: "loopStatus", platform: p.id, label: p.label, running: true, url: location.href }).catch(() => {
      });
      try {
        const leftMs = wallLeftMs(p.id);
        if (leftMs > 0) {
          clog("warn", `${p.label} forced pass skipped; cooldown active for ${Math.ceil(leftMs / 6e4)}m`, p.label);
          await reportForcedCycleHealth(p, "forced_cycle_skipped", "cooldown", {
            cooldown_left_ms: Math.round(leftMs)
          });
          return;
        }
        const shell = detectRecoverablePageShell(p.id);
        if (shell) {
          const clicked = await attemptRecoverablePageInteraction(p.id, shell);
          await reportRecoverablePageShell(p, shell);
          await reportForcedCycleHealth(p, "forced_cycle_skipped", shell.reason || "recoverable_error_shell", {
            content_counts: shell.content_counts || pageContentCounts(),
            recovery_click_attempted: clicked || null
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
          `${p.label} forced scrape pass timed out after ${Math.ceil(timeoutMs / 6e4)}m`,
          "UCOneShotTimeout"
        );
        ONE_SHOT_TIMEOUT_STREAK = 0;
        await reportForcedCycleHealth(p, "forced_cycle_finished", reason || "manual", {
          cycle_targets: asCycleNumber(stats && stats.targets),
          cycle_saved: asCycleNumber(stats && stats.saved),
          cycle_discovered: asCycleNumber(stats && stats.discovered)
        });
        if (!stats || !stats.skip_cycle_report) {
          await send({ type: "cycleReport", platform: p.label, ...stats }).catch(() => {
          });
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
          scrape_pass_forced_clear: e && e.name === "UCOneShotTimeout" ? true : null
        });
        if (e && e.name === "UCOneShotTimeout" && ONE_SHOT_TIMEOUT_STREAK >= timeoutReloadStreak(p.id)) {
          scheduleOneShotReload(p, `timed out ${ONE_SHOT_TIMEOUT_STREAK}x`);
        }
      } finally {
        ONE_SHOT_RUNNING = false;
        ONE_SHOT_STARTED_AT = 0;
        ONE_SHOT_REASON = "";
        await send({ type: "loopStatus", platform: p.id, label: p.label, running: LOOP_RUNNING, url: location.href }).catch(() => {
        });
      }
    }
    const pendingBlobFetches = /* @__PURE__ */ new Map();
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (!msg) {
        try {
          sendResponse({ ok: false, reason: "empty_message" });
        } catch (_) {
        }
        return false;
      }
      if (!ucContentScriptCurrent()) {
        try {
          sendResponse({ ok: false, reason: "content_script_not_current" });
        } catch (_) {
        }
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
          try {
            sendResponse({ ok: false, reason: "main_world_reply_timeout" });
          } catch (_) {
          }
        }, 43e3);
        pendingBlobFetches.set(reqId, {
          timer,
          resolve(result) {
            try {
              sendResponse(result);
            } catch (_) {
            }
          }
        });
        window.postMessage({
          __uc_cmd: "fetch_blob",
          reqId,
          url,
          maxBytes: msg.maxBytes || null
        }, "*");
        return true;
      }
      if (msg.type === "revokeBlobInMainWorld") {
        if (typeof msg.blobUrl === "string" && msg.blobUrl) {
          window.postMessage({ __uc_cmd: "revoke_blob", blobUrl: msg.blobUrl }, "*");
        }
        try {
          sendResponse({ ok: true });
        } catch (_) {
        }
        return false;
      }
      if (msg.type === "ensureLoop" || msg.type === "scrapeCycle") {
        const p = currentPlatform();
        const progressAgeMs = loopProgressAgeMs();
        const staleMs = loopStaleMs(p && p.id);
        sendResponse({
          ok: true,
          running: LOOP_RUNNING,
          forced: msg.type === "scrapeCycle",
          loop_progress_age_ms: progressAgeMs,
          stale_after_ms: staleMs
        });
        send({
          type: "loopStatus",
          platform: p && p.id,
          label: p && p.label,
          running: LOOP_RUNNING,
          url: location.href,
          health_status: msg.type === "scrapeCycle" ? "watchdog_scrape_nudge" : "watchdog_loop_nudge",
          health_reason: msg.reason || msg.type,
          content_age_seconds: Math.round(progressAgeMs / 1e3),
          stale_after_ms: staleMs
        }).catch(() => {
        });
        if (msg.type === "scrapeCycle") runOneShotCycle(msg.reason || "manual");
        else if (!LOOP_RUNNING) mainLoop();
        else if (/browser_content_stale|stale/i.test(msg.reason || "") && progressAgeMs > staleMs) {
          reportForcedCycleHealth(p, "loop_stale_reloading", msg.reason || "browser_content_stale", {
            loop_progress_age_ms: progressAgeMs,
            stale_after_ms: staleMs
          }).finally(() => scheduleOneShotReload(p, "loop stale"));
        } else if (/browser_content_stale|stale/i.test(msg.reason || "")) {
          reportForcedCycleHealth(p, "ensure_loop_already_running", msg.reason || "browser_content_stale", {
            loop_progress_age_ms: progressAgeMs,
            stale_after_ms: staleMs
          });
        }
        return false;
      }
    });
    window.addEventListener("message", (ev) => {
      if (!ucContentScriptCurrent()) return;
      const m = ev.data;
      if (!m || m.__uc !== true) return;
      const where = (() => {
        try {
          return (location.pathname.match(/^\/@?([^/?#]+)/) || [, "feed"])[1].slice(0, 30);
        } catch (e) {
          return "feed";
        }
      })();
      if (m.type === "blob_fetch_result" && m.reqId && pendingBlobFetches.has(m.reqId)) {
        const entry = pendingBlobFetches.get(m.reqId);
        pendingBlobFetches.delete(m.reqId);
        clearTimeout(entry.timer);
        entry.resolve({
          ok: !!m.ok,
          blobUrl: m.blobUrl || null,
          size: m.size || 0,
          mimeType: m.mimeType || "",
          reason: m.reason || null
        });
        return;
      }
      if (m.type === "posts" && Array.isArray(m.posts) && m.posts.length) {
        send({ type: "posts", platform: m.platform, username: where, posts: m.posts }).catch(() => {
        });
      } else if (m.type === "ingest" && Array.isArray(m.items) && m.items.length) {
        send({
          type: "ingest",
          platform: m.platform,
          username: m.username || where,
          items: m.items
        }).catch(() => {
        });
      } else if (m.type === "users" && Array.isArray(m.users) && m.users.length) {
        send({ type: "users", platform: m.platform, context: m.context || "seen", owner: m.owner || null, users: m.users }).catch(() => {
        });
      } else if (m.type === "x_profiles" && m.platform === "x" && Array.isArray(m.profiles) && m.profiles.length) {
        const owner = ownerFromStoredOrDom("x", xLoggedInOwner);
        (async () => {
          for (const profile of m.profiles.slice(0, 40)) {
            await send({ type: "profile", platform: "x", profile, owner: { username: owner } }).catch(() => {
            });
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
          streams: m.streams || {}
        }).catch(() => {
        });
      }
    });
    try {
      const _bootP = currentPlatform() || {};
      const _bootPayload = withDirectVersion({
        platform: _bootP.id || "unknown",
        label: _bootP.label || null,
        running: true,
        url: location.href,
        tab_id: "content_direct",
        health_status: "content_script_boot",
        health_reason: "first-boot ping before mainLoop starts"
      });
      chrome.runtime.sendMessage({
        type: "swFetchProxy",
        path: "/social/browser-heartbeat",
        payload: _bootPayload
      }).catch(() => {
      });
    } catch (e) {
    }
    send({ type: "tabReady", platform: (currentPlatform() || {}).id }).catch(() => {
    });
    mainLoop();
  })();
})();
//# sourceMappingURL=content.js.map
