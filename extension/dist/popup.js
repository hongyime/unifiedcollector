"use strict";
(() => {
  // src/shared/log.ts
  var LOG_KEY = "ucLog";
  async function readLog() {
    try {
      const { [LOG_KEY]: cur = [] } = await chrome.storage.local.get(LOG_KEY);
      return Array.isArray(cur) ? cur : [];
    } catch (e) {
      return [];
    }
  }
  async function clearLog() {
    try {
      await chrome.storage.local.set({ [LOG_KEY]: [] });
    } catch (e) {
    }
  }

  // src/shared/ingest_client.ts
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
  async function ingestBase() {
    if (_cachedIngestBase) return _cachedIngestBase;
    try {
      const { ingestBase: ingestBase2 } = await chrome.storage.local.get("ingestBase");
      _cachedIngestBase = safeEndpointBase(ingestBase2, DEFAULT_INGEST);
    } catch (e) {
      _cachedIngestBase = DEFAULT_INGEST;
    }
    return _cachedIngestBase;
  }

  // src/popup.ts
  var $ = (id) => document.getElementById(id);
  var SCRAPER_URLS = [
    "https://www.instagram.com/*",
    "https://www.tiktok.com/*",
    "https://www.lemon8-app.com/*",
    "https://x.com/*",
    "https://www.threads.com/*",
    "https://www.facebook.com/*"
  ];
  function ago(ts) {
    if (!ts) return "\u2014";
    const s = Math.max(0, Math.floor((Date.now() - ts) / 1e3));
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    return Math.floor(s / 3600) + "h ago";
  }
  function hhmmss(ts) {
    return new Date(ts).toLocaleTimeString([], { hour12: false });
  }
  async function renderStatus() {
    const { ucStatus = {} } = await chrome.storage.local.get("ucStatus");
    const tabs = await chrome.tabs.query({ url: SCRAPER_URLS });
    const nTabs = tabs ? tabs.length : 0;
    $("tab").innerHTML = nTabs ? `<span class="dot ok"></span>${nTabs} open` : `<span class="dot bad"></span>none \u2014 open one below`;
    try {
      const base = await ingestBase();
      const ctrl = new AbortController();
      const to = setTimeout(() => ctrl.abort(), 2500);
      const r = await fetch(base + "/health", { signal: ctrl.signal });
      clearTimeout(to);
      $("ingestStatus").innerHTML = r.ok ? `<span class="dot ok"></span>connected` : `<span class="dot bad"></span>HTTP ${r.status}`;
    } catch (e) {
      $("ingestStatus").innerHTML = `<span class="dot bad"></span>unreachable`;
    }
    const fresh = ucStatus.lastLoopPing && Date.now() - ucStatus.lastLoopPing < 8 * 6e4;
    if (!nTabs) {
      $("scrapeState").innerHTML = `<span class="dot idle"></span>paused \u2014 open a social tab`;
    } else if (ucStatus.cooldownUntil && Date.now() < ucStatus.cooldownUntil) {
      const m = Math.max(1, Math.round((ucStatus.cooldownUntil - Date.now()) / 6e4));
      $("scrapeState").innerHTML = `<span class="dot warn"></span>cooling down ~${m}m (rate-limit)`;
    } else if (ucStatus.loopRunning && fresh) {
      $("scrapeState").innerHTML = `<span class="dot ok"></span>running${ucStatus.loopPlatform ? " \xB7 " + ucStatus.loopPlatform : ""}`;
    } else {
      $("scrapeState").innerHTML = `<span class="dot warn"></span>starting\u2026 keep the tab open`;
    }
    $("last").textContent = ucStatus.lastCycle ? `${ago(ucStatus.lastCycleAt)} \xB7 ${ucStatus.lastCycle.saved} media candidate(s), ${ucStatus.lastCycle.discovered} found` : "\u2014";
    $("keepalive").textContent = "Scraping runs continuously inside your open, logged-in social tabs (rate-limited + jittered). It starts on its own and pauses when no tab is open \u2014 nothing to press.";
  }
  async function renderLog() {
    const ucLog = await readLog();
    const el = $("log");
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    el.innerHTML = ucLog.slice(-120).map((e) => `<div class="line"><span class="t">${hhmmss(e.t)}</span> <span class="${e.level}">${escapeHtml(e.msg)}</span></div>`).join("");
    if (atBottom) el.scrollTop = el.scrollHeight;
  }
  function escapeHtml(s) {
    return String(s).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);
  }
  async function refresh() {
    await renderStatus();
    await renderLog();
  }
  async function load() {
    const { ingestBase: ingestBase2, uc_bridge_secret } = await chrome.storage.local.get(["ingestBase", "uc_bridge_secret"]);
    $("ingest").value = ingestBase2 || DEFAULT_INGEST;
    $("bridgeSecret").value = uc_bridge_secret || "";
    await refresh();
  }
  $("save").addEventListener("click", async () => {
    const ingestBase2 = safeEndpointBase($("ingest").value, DEFAULT_INGEST);
    const uc_bridge_secret = $("bridgeSecret").value.trim();
    await chrome.storage.local.set({ ingestBase: ingestBase2, uc_bridge_secret });
    refresh();
  });
  $("bridgeSecret").addEventListener("change", async () => {
    await chrome.storage.local.set({ uc_bridge_secret: $("bridgeSecret").value.trim() });
  });
  $("clear").addEventListener("click", async () => {
    await clearLog();
    renderLog();
  });
  $("copy").addEventListener("click", async () => {
    const ucLog = await readLog();
    const text = ucLog.map((e) => `${hhmmss(e.t)} [${e.level}] ${e.msg}`).join("\n");
    try {
      await navigator.clipboard.writeText(text);
      $("copy").textContent = "copied!";
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
        $("copy").textContent = "copied!";
      } catch (e2) {
        $("copy").textContent = "copy failed";
      }
      ta.remove();
    }
    setTimeout(() => $("copy").textContent = "copy", 1500);
  });
  async function openControlTabsPage() {
    const url = chrome.runtime.getURL("tabs.html");
    try {
      const tabs = await chrome.tabs.query({});
      const existing = (tabs || []).find((tab) => String(tab.url || "").startsWith(url));
      if (existing && existing.id != null) {
        await chrome.tabs.update(existing.id, { active: true, pinned: false });
        if (existing.windowId != null) {
          await chrome.windows.update(existing.windowId, { focused: true }).catch(() => {
          });
        }
        return;
      }
    } catch (e) {
    }
    let windowId = null;
    try {
      const all = await chrome.tabs.query({});
      const counts = /* @__PURE__ */ new Map();
      for (const t of all || []) {
        if (t.windowId == null) continue;
        counts.set(t.windowId, (counts.get(t.windowId) || 0) + 1);
      }
      let best = 0;
      for (const [wid, c] of counts.entries()) {
        if (c > best || c === best && (windowId == null || wid < windowId)) {
          windowId = wid;
          best = c;
        }
      }
    } catch (e) {
    }
    await chrome.tabs.create({ url, pinned: false, ...windowId != null ? { windowId } : {} });
  }
  $("tabsBtn").addEventListener("click", () => {
    openControlTabsPage().catch(() => {
    });
  });
  load();
  setInterval(refresh, 1500);
})();
