"use strict";
(() => {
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
  async function controlBase() {
    if (_cachedControlBase) return _cachedControlBase;
    try {
      const { controlBase: controlBase2 } = await chrome.storage.local.get("controlBase");
      _cachedControlBase = safeEndpointBase(controlBase2, DEFAULT_CONTROL);
    } catch (e) {
      _cachedControlBase = DEFAULT_CONTROL;
    }
    return _cachedControlBase;
  }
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
  async function postJsonWithTimeout(url, payload, timeoutMs = 1e4) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const r = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
        body: JSON.stringify(payload),
        signal: ctrl.signal
      });
      const body = await r.text().catch(() => "");
      if (!r.ok) throw new Error(`HTTP ${r.status}${body ? ": " + body.slice(0, 180) : ""}`);
      return { response: r, body };
    } finally {
      clearTimeout(timer);
    }
  }

  // src/shared/log.ts
  var LOG_KEY = "ucLog";
  var LOG_MAX = 200;
  async function log(level, msg) {
    const entry = { t: Date.now(), level, msg };
    try {
      const { [LOG_KEY]: cur = [] } = await chrome.storage.local.get(LOG_KEY);
      cur.push(entry);
      while (cur.length > LOG_MAX) cur.shift();
      await chrome.storage.local.set({ [LOG_KEY]: cur });
    } catch (e) {
    }
    console.log(`[UC ${level}] ${msg}`);
  }

  // src/background/scrape_config.ts
  var _scrapeConfigDisabled = /* @__PURE__ */ new Set();
  var _scrapeConfig = {};
  var _scrapeConfigFetchedAt = 0;
  var SCRAPE_CONFIG_TTL_MS = 6e4;
  async function refreshScrapeConfig() {
    const now = Date.now();
    if (now - _scrapeConfigFetchedAt < SCRAPE_CONFIG_TTL_MS) return;
    _scrapeConfigFetchedAt = now;
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 5e3);
      let r;
      try {
        const control = await controlBase();
        r = await fetch(control + "/social/scrape-config", { signal: ctrl.signal });
      } finally {
        clearTimeout(timer);
      }
      if (!r || !r.ok) return;
      const cfg = await r.json();
      if (cfg && Array.isArray(cfg.disabled)) {
        _scrapeConfigDisabled = new Set(cfg.disabled.map((s) => String(s).toLowerCase()));
        _scrapeConfig = cfg;
      }
    } catch (e) {
    }
  }
  async function platformScrapeDisabled(platform) {
    const id = platform && (platform.id || platform.label);
    if (!id) return false;
    try {
      await refreshScrapeConfig();
    } catch (e) {
      return false;
    }
    return _scrapeConfigDisabled.has(String(id).toLowerCase());
  }
  async function browserPacing(platform, account) {
    await refreshScrapeConfig();
    const id = String(platform || "").toLowerCase();
    const profile = _scrapeConfig && _scrapeConfig.profiles && _scrapeConfig.profiles[id] || {};
    if (_scrapeConfigDisabled.has(id) || profile.mode === "manually_paused") {
      return { ...profile, mode: "manually_paused", volume_profile: "manual" };
    }
    const recoveryProfiles = Array.isArray(profile.recovery_profiles) ? profile.recovery_profiles : [];
    const normalizedAccount = String(account || "").trim().replace(/^@/, "").toLowerCase();
    const recovery = recoveryProfiles.find((value) => {
      const profileAccount = String(value && value.account || "").trim().replace(/^@/, "").toLowerCase();
      return !profileAccount || !normalizedAccount || profileAccount === normalizedAccount;
    });
    if (recovery) {
      return {
        ...profile,
        mode: recovery.exit_required ? "recovery_exit" : "restricted",
        volume_profile: "restricted"
      };
    }
    if (profile.mode === "cooldown") return { ...profile, mode: "cooldown", volume_profile: "cooldown" };
    return { ...profile, mode: "near_live_polling", volume_profile: "normal" };
  }

  // src/background/tab_recovery.ts
  var HOME_NAV_HARD_REFRESH_PLATFORMS = /* @__PURE__ */ new Set(["x", "threads", "lemon8"]);
  var lastForcedCycleByTab = {};
  var lastForcedReloadByTab = {};
  var lastForcedFailureByTab = {};
  var FORCED_CYCLE_DEBOUNCE_MS = 5 * 60 * 1e3;
  var FORCED_CYCLE_HARD_RELOAD_MS_BY_PLATFORM = {
    x: 5 * 60 * 1e3,
    facebook: 7 * 60 * 1e3,
    tiktok: 6 * 60 * 1e3,
    lemon8: 6 * 60 * 1e3,
    threads: 6 * 60 * 1e3,
    strava: 7 * 60 * 1e3,
    instagram: 12 * 60 * 1e3
  };
  var FORCED_CYCLE_RELOAD_DEBOUNCE_MS = 4 * 60 * 1e3;
  var FORCED_CYCLE_FAILURE_DEBOUNCE_MS = 90 * 1e3;
  var TAB_MESSAGE_TIMEOUT_MS = 3e4;
  var MESSAGE_TIMEOUT_STALE_RELOAD_SECONDS_BY_PLATFORM = {
    facebook: 10 * 60,
    instagram: 10 * 60,
    lemon8: 10 * 60,
    x: 10 * 60,
    tiktok: 10 * 60,
    threads: 10 * 60
  };
  var EXTENSION_AUTO_RELOAD_STATE_KEY = "ucExtensionAutoReloadState";
  var EXTENSION_AUTO_RELOAD_DEBOUNCE_MS = 30 * 1e3;
  var EXTENSION_AUTO_RELOAD_DELAY_MS = 1200;
  var EXTENSION_AUTO_RELOAD_MAX_ATTEMPTS = 8;
  var EXTENSION_AUTO_RELOAD_ALARM = "uc-extension-auto-reload";
  function forcedCycleHardReloadMs(platformId) {
    return FORCED_CYCLE_HARD_RELOAD_MS_BY_PLATFORM[platformId] || 5 * 60 * 1e3;
  }
  function hardRefreshNavigationUrl(platform, currentUrl, now) {
    if (!platform || !HOME_NAV_HARD_REFRESH_PLATFORMS.has(platform.id)) return null;
    const current = String(currentUrl || "");
    if (platform.id === "x") {
      return "https://x.com/home";
    }
    if (platform.id === "threads") {
      return `https://www.threads.com/?uc_recover=${Math.floor(now / 1e3)}`;
    }
    return platform.url && current !== platform.url ? platform.url : null;
  }
  function isNoReceiverError(err) {
    return /Could not establish connection|Receiving end does not exist|Extension context invalidated/i.test(
      String(err && err.message || err || "")
    );
  }
  function isTabMessageTimeout(err) {
    return /tab message timed out/i.test(String(err && err.message || err || ""));
  }
  function messageTimeoutStaleReloadSeconds(platformId) {
    return MESSAGE_TIMEOUT_STALE_RELOAD_SECONDS_BY_PLATFORM[platformId] || 10 * 60;
  }
  async function sendTabMessageWithTimeout(tabId, message, timeoutMs = TAB_MESSAGE_TIMEOUT_MS) {
    let timer = null;
    try {
      return await Promise.race([
        chrome.tabs.sendMessage(tabId, message),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("tab message timed out")), timeoutMs);
        })
      ]);
    } finally {
      if (timer) clearTimeout(timer);
    }
  }
  async function recordServiceWorkerRecovery(base, tab, platform, status, reason, extra = {}) {
    if (!base || !platform || !platform.id) return;
    try {
      await postJsonWithTimeout(base + "/social/browser-heartbeat", withExtensionVersion({
        platform: platform.id,
        label: platform.label || platform.id,
        running: true,
        tab_id: tab && tab.id != null ? tab.id : null,
        url: tab && tab.url ? tab.url : null,
        page_title: tab && tab.title ? tab.title : null,
        health_status: status,
        health_reason: reason || null,
        service_worker_recovery: true,
        ...extra
      }), SCRAPER_HEARTBEAT_TIMEOUT_MS);
    } catch (e) {
    }
  }
  async function refreshContentScriptAndNudge(base, tab, platform, reason, extra = {}) {
    if (!tab || tab.id == null || !platform || !platform.id) return false;
    let freshTab = tab;
    try {
      freshTab = await chrome.tabs.get(tab.id);
    } catch (e) {
    }
    const refreshed = await hardRefreshForcedCycleTab(base, freshTab, platform, reason || "content_script_receiver_missing", {
      ...extra,
      recovery: "manifest_content_script_refresh"
    });
    await recordServiceWorkerRecovery(base, freshTab, platform, "content_script_manifest_refresh_scheduled", reason || "content_script_receiver_missing", {
      ...extra,
      refresh_ok: refreshed || null
    });
    return refreshed;
  }
  var POST_RELOAD_NUDGE_DELAY_MS_BY_PLATFORM = {
    facebook: 3e4,
    instagram: 25e3,
    lemon8: 25e3,
    threads: 45e3,
    tiktok: 75e3,
    x: 75e3
  };
  var POST_RELOAD_NUDGE_RETRY_DELAY_MS_BY_PLATFORM = {
    threads: 6e4,
    tiktok: 9e4,
    x: 9e4
  };
  function postReloadScrapeNudgeDelayMs(platform, extra = {}) {
    if (Number.isFinite(Number(extra.post_reload_delay_ms)) && Number(extra.post_reload_delay_ms) > 0) {
      return Number(extra.post_reload_delay_ms);
    }
    return POST_RELOAD_NUDGE_DELAY_MS_BY_PLATFORM[platform && platform.id] || 12e3;
  }
  function postReloadScrapeNudgeRetryDelayMs(platform) {
    return POST_RELOAD_NUDGE_RETRY_DELAY_MS_BY_PLATFORM[platform && platform.id] || 45e3;
  }
  function schedulePostReloadScrapeNudge(base, tab, platform, reason, extra = {}) {
    if (!tab || tab.id == null || !platform || !platform.id) return;
    const tabId = tab.id;
    const delayMs = postReloadScrapeNudgeDelayMs(platform, extra);
    setTimeout(() => {
      (async () => {
        let freshTab = tab;
        try {
          freshTab = await chrome.tabs.get(tabId);
        } catch (e) {
        }
        try {
          await sendTabMessageWithTimeout(tabId, {
            type: "scrapeCycle",
            reason: reason || "post_reload_recovery"
          });
          await recordServiceWorkerRecovery(base, freshTab, platform, "post_reload_scrape_nudge_sent", reason || "post_reload_recovery", {
            ...extra,
            post_reload_delay_ms: delayMs
          });
        } catch (e) {
          const messageTimedOut = isTabMessageTimeout(e);
          if (isNoReceiverError(e)) {
            const refreshed = await refreshContentScriptAndNudge(base, freshTab, platform, reason || "post_reload_recovery", {
              ...extra,
              post_reload_delay_ms: delayMs,
              recovery: "post_reload_manifest_refresh"
            });
            if (refreshed) return;
          }
          if (messageTimedOut && !extra.post_reload_retry) {
            const retryDelayMs = postReloadScrapeNudgeRetryDelayMs(platform);
            await recordServiceWorkerRecovery(base, freshTab, platform, "post_reload_scrape_nudge_retry_scheduled", reason || "post_reload_recovery", {
              ...extra,
              cycle_error: e && e.message ? e.message : String(e),
              message_timeout: true,
              post_reload_delay_ms: delayMs,
              post_reload_retry_delay_ms: retryDelayMs
            });
            schedulePostReloadScrapeNudge(base, freshTab, platform, reason || "post_reload_recovery", {
              ...extra,
              post_reload_retry: true,
              post_reload_delay_ms: retryDelayMs
            });
            return;
          }
          if (messageTimedOut) {
            const refreshed = await refreshContentScriptAndNudge(base, freshTab, platform, reason || "post_reload_recovery", {
              ...extra,
              cycle_error: e && e.message ? e.message : String(e),
              message_timeout: true,
              post_reload_delay_ms: delayMs,
              recovery: "post_reload_timeout_manifest_refresh"
            });
            if (refreshed) return;
          }
          await recordServiceWorkerRecovery(base, freshTab, platform, "post_reload_scrape_nudge_failed", reason || "post_reload_recovery", {
            ...extra,
            cycle_error: e && e.message ? e.message : String(e),
            message_timeout: messageTimedOut || null,
            post_reload_delay_ms: delayMs
          });
        }
      })().catch(() => {
      });
    }, delayMs);
  }
  async function hardRefreshForcedCycleTab(base, tab, platform, reason, extra = {}) {
    if (!tab || tab.id == null || !platform || !platform.id) return false;
    const now = Date.now();
    const key = String(tab.id);
    const lastReloadAt = Number(lastForcedReloadByTab[key] || 0);
    if (lastReloadAt && now - lastReloadAt < FORCED_CYCLE_RELOAD_DEBOUNCE_MS) {
      await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_reload_skipped", "reload_debounce", {
        reload_age_ms: now - lastReloadAt,
        ...extra
      });
      return false;
    }
    const currentUrl = tab && tab.url ? String(tab.url) : "";
    const targetUrl = hardRefreshNavigationUrl(platform, currentUrl, now);
    await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_hard_refresh", reason || "forced_cycle_recovery", {
      ...extra,
      recovery_nav: targetUrl ? "home_url" : "reload",
      recovery_target_url: targetUrl || null
    });
    if (targetUrl) {
      await chrome.tabs.update(tab.id, { url: targetUrl });
    } else {
      await chrome.tabs.reload(tab.id, { bypassCache: true });
    }
    lastForcedReloadByTab[key] = now;
    lastForcedCycleByTab[key] = 0;
    schedulePostReloadScrapeNudge(base, tab, platform, reason || "forced_cycle_recovery", extra);
    return true;
  }
  async function refreshTabForMissingContentScript(base, tab, platform, reason, extra = {}) {
    if (!tab || tab.id == null || !platform || !platform.id) return false;
    return refreshContentScriptAndNudge(base, tab, platform, reason || "content_script_receiver_missing", {
      recovery: "manifest_content_script_refresh",
      ...extra
    });
  }
  function parseHeartbeatResponseBody(responseBody) {
    if (!responseBody) return null;
    if (typeof responseBody === "object") return responseBody;
    try {
      return JSON.parse(String(responseBody));
    } catch (e) {
      return null;
    }
  }
  function normalizeExtensionVersion(value) {
    return String(value || "").trim().replace(/^v/i, "");
  }
  async function maybeAutoReloadExtension(base, tab, platform, body, reason) {
    if (!body || body.reload_extension !== true) return false;
    const expected = normalizeExtensionVersion(body.expected_extension_version);
    const current = normalizeExtensionVersion(extensionVersion());
    if (!expected || !current || expected === current) return false;
    const now = Date.now();
    const stored = await chrome.storage.local.get(EXTENSION_AUTO_RELOAD_STATE_KEY);
    const state = stored[EXTENSION_AUTO_RELOAD_STATE_KEY] || {};
    const attempts = state.expected === expected ? Number(state.attempts || 0) : 0;
    const lastAt = state.expected === expected ? Number(state.last_at || 0) : 0;
    const reloadReason = body.reload_reason || reason || "extension_version_mismatch";
    if (attempts >= EXTENSION_AUTO_RELOAD_MAX_ATTEMPTS) {
      await recordServiceWorkerRecovery(base, tab, platform, "extension_auto_reload_gave_up", reloadReason, {
        expected_extension_version: expected,
        current_extension_version: current,
        reload_attempts: attempts,
        reload_max_attempts: EXTENSION_AUTO_RELOAD_MAX_ATTEMPTS
      });
      return false;
    }
    if (lastAt && now - lastAt < EXTENSION_AUTO_RELOAD_DEBOUNCE_MS) {
      await recordServiceWorkerRecovery(base, tab, platform, "extension_auto_reload_debounced", reloadReason, {
        expected_extension_version: expected,
        current_extension_version: current,
        reload_attempts: attempts,
        reload_age_ms: now - lastAt
      });
      return true;
    }
    const nextAttempts = attempts + 1;
    await chrome.storage.local.set({
      [EXTENSION_AUTO_RELOAD_STATE_KEY]: {
        expected,
        attempts: nextAttempts,
        last_at: now
      }
    });
    await recordServiceWorkerRecovery(base, tab, platform, "extension_auto_reload_scheduled", reloadReason, {
      expected_extension_version: expected,
      current_extension_version: current,
      reload_attempt: nextAttempts,
      reload_delay_ms: EXTENSION_AUTO_RELOAD_DELAY_MS
    });
    await log("warn", `extension ${current} is older than expected ${expected}; reloading extension`);
    try {
      await chrome.alarms.create(EXTENSION_AUTO_RELOAD_ALARM, { when: Date.now() + EXTENSION_AUTO_RELOAD_DELAY_MS });
    } catch (e) {
    }
    try {
      chrome.runtime.reload();
    } catch (e) {
    }
    return true;
  }
  async function _handleStaleForcedCycle(base, tab, platform, body, key, now, lastForcedAt, forcedAgeMs, hardReloadMs) {
    if (!lastForcedAt || forcedAgeMs <= hardReloadMs) return false;
    const lastReloadAt = Number(lastForcedReloadByTab[key] || 0);
    if (!lastReloadAt || now - lastReloadAt > FORCED_CYCLE_RELOAD_DEBOUNCE_MS) {
      try {
        await hardRefreshForcedCycleTab(base, tab, platform, "stale_forced_cycle", {
          forced_age_ms: forcedAgeMs,
          hard_reload_ms: hardReloadMs,
          content_age_seconds: body.content_age_seconds || null
        });
        await log("warn", `${platform.label}: stale forced scrape did not finish after ${Math.round(forcedAgeMs / 1e3)}s; hard-refreshed tab`);
      } catch (e) {
        await log("warn", `${platform.label}: stale forced scrape hard-refresh failed: ${e && e.message ? e.message : e}`);
      }
      return true;
    }
    return false;
  }
  async function _handleForcedCycleFailure(base, tab, platform, body, key, firstErr) {
    const cycleError = firstErr && firstErr.message ? firstErr.message : String(firstErr);
    const failKey = `${key}:${platform && platform.id ? platform.id : "unknown"}`;
    const lastFailureAt = Number(lastForcedFailureByTab[failKey] || 0);
    const failureAgeMs = lastFailureAt ? Date.now() - lastFailureAt : 0;
    const receiverMissing = isNoReceiverError(firstErr);
    const messageTimedOut = isTabMessageTimeout(firstErr);
    if (receiverMissing && lastFailureAt && failureAgeMs < FORCED_CYCLE_FAILURE_DEBOUNCE_MS) {
      await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_request_debounced", body.force_reason || "browser_content_stale", {
        content_age_seconds: body.content_age_seconds || null,
        cycle_error: cycleError,
        failure_age_ms: failureAgeMs,
        no_receiver: true
      });
      return;
    }
    lastForcedFailureByTab[failKey] = Date.now();
    if (messageTimedOut) {
      const contentAgeSeconds = Number(body.content_age_seconds || 0);
      const staleReloadSeconds = messageTimeoutStaleReloadSeconds(platform && platform.id);
      if (Number.isFinite(contentAgeSeconds) && contentAgeSeconds >= staleReloadSeconds) {
        const reloaded = await hardRefreshForcedCycleTab(base, tab, platform, "message_timeout_content_stale", {
          content_age_seconds: contentAgeSeconds,
          stale_reload_seconds: staleReloadSeconds,
          cycle_error: cycleError,
          message_timeout: true,
          recovery: "message_timeout_stale_refresh"
        });
        await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_request_timed_out", body.force_reason || "browser_content_stale", {
          content_age_seconds: contentAgeSeconds,
          stale_reload_seconds: staleReloadSeconds,
          cycle_error: cycleError,
          message_timeout: true,
          stale_refresh_attempted: true,
          stale_refresh_ok: reloaded || null
        });
        if (!reloaded) {
          const refreshed2 = await refreshContentScriptAndNudge(base, tab, platform, "forced_cycle_reload_debounced_timeout", {
            content_age_seconds: contentAgeSeconds,
            stale_reload_seconds: staleReloadSeconds,
            cycle_error: cycleError,
            message_timeout: true,
            recovery: "reload_debounced_manifest_refresh"
          });
          await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_reload_debounced_refresh", body.force_reason || "browser_content_stale", {
            content_age_seconds: contentAgeSeconds,
            stale_reload_seconds: staleReloadSeconds,
            cycle_error: cycleError,
            message_timeout: true,
            refresh_attempted: true,
            refresh_ok: refreshed2 || null
          });
        }
        await log("warn", `${platform.label}: stale-content forced scrape message timed out; ${reloaded ? "hard-refreshed stale tab" : "refresh skipped by debounce"}`);
        return;
      }
      const refreshed = await refreshContentScriptAndNudge(base, tab, platform, "forced_cycle_message_timeout", {
        content_age_seconds: body.content_age_seconds || null,
        cycle_error: cycleError,
        message_timeout: true,
        recovery: "message_timeout_manifest_refresh"
      });
      await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_request_timed_out", body.force_reason || "browser_content_stale", {
        content_age_seconds: body.content_age_seconds || null,
        cycle_error: cycleError,
        message_timeout: true,
        refresh_attempted: true,
        refresh_ok: refreshed || null
      });
      await log("warn", `${platform.label}: stale-content forced scrape message timed out; ${refreshed ? "hard-refreshed tab for manifest content script" : "leaving the tab running and retrying later"}`);
      return;
    }
    await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_request_failed", body.force_reason || "browser_content_stale", {
      content_age_seconds: body.content_age_seconds || null,
      cycle_error: cycleError,
      no_receiver: receiverMissing || null
    });
    try {
      if (receiverMissing) {
        try {
          const reloaded2 = await refreshTabForMissingContentScript(base, tab, platform, "content_script_receiver_missing", {
            content_age_seconds: body.content_age_seconds || null,
            cycle_error: cycleError,
            no_receiver: true
          });
          if (reloaded2) {
            await log("warn", `${platform.label}: content script receiver missing; hard-refreshed tab so manifest content.js can reload`);
            return;
          }
        } catch (refreshErr) {
          await recordServiceWorkerRecovery(base, tab, platform, "content_script_refresh_failed", "content_script_receiver_missing", {
            content_age_seconds: body.content_age_seconds || null,
            cycle_error: cycleError,
            refresh_error: refreshErr && refreshErr.message ? refreshErr.message : String(refreshErr),
            no_receiver: true
          });
        }
      }
      const reloaded = await hardRefreshForcedCycleTab(base, tab, platform, receiverMissing ? "content_script_receiver_missing" : "failed_force_message", {
        content_age_seconds: body.content_age_seconds || null,
        cycle_error: cycleError,
        no_receiver: receiverMissing || null
      });
      if (reloaded) {
        await log("warn", `${platform.label}: stale-content forced scrape failed; hard-refreshed tab (${cycleError})`);
      } else {
        await log("warn", `${platform.label}: stale-content forced scrape failed; reload already debounced (${cycleError})`);
      }
    } catch (reloadErr) {
      await log("warn", `${platform.label}: stale-content forced scrape failed and hard-refresh failed: ${reloadErr && reloadErr.message ? reloadErr.message : reloadErr}`);
    }
  }
  async function maybeForceScrapeCycle(tab, platform, responseBody, reason, base = null) {
    const body = parseHeartbeatResponseBody(responseBody);
    if (!body) return;
    if (await platformScrapeDisabled(platform)) {
      return;
    }
    const reloadScheduled = await maybeAutoReloadExtension(base, tab, platform, body, reason);
    if (reloadScheduled || body.force_cycle !== true || !tab || !tab.id) return;
    const now = Date.now();
    const key = String(tab.id);
    const lastForcedAt = Number(lastForcedCycleByTab[key] || 0);
    const forcedAgeMs = lastForcedAt ? now - lastForcedAt : 0;
    const hardReloadMs = forcedCycleHardReloadMs(platform && platform.id);
    if (await _handleStaleForcedCycle(base, tab, platform, body, key, now, lastForcedAt, forcedAgeMs, hardReloadMs)) return;
    if (lastForcedAt && forcedAgeMs < FORCED_CYCLE_DEBOUNCE_MS) return;
    const recoveryMessage = {
      type: "scrapeCycle",
      reason: body.force_reason || "browser_content_stale",
      content_age_seconds: body.content_age_seconds || null
    };
    try {
      lastForcedCycleByTab[key] = now;
      await sendTabMessageWithTimeout(tab.id, recoveryMessage);
      await recordServiceWorkerRecovery(base, tab, platform, "forced_cycle_request_sent", body.force_reason || "browser_content_stale", {
        content_age_seconds: body.content_age_seconds || null,
        message_type: recoveryMessage.type
      });
      await log("warn", `${platform.label}: nudged scraper loop because browser content is stale`);
    } catch (firstErr) {
      await _handleForcedCycleFailure(base, tab, platform, body, key, firstErr);
    }
  }
  async function scheduleMaybeForceScrapeCycle(tab, platform, responseBody, reason, base = null) {
    try {
      await maybeForceScrapeCycle(tab, platform, responseBody, reason, base);
    } catch (e) {
      await log("warn", `${platform && platform.label ? platform.label : "scraper"} recovery failed: ${e && e.message ? e.message : e}`);
    }
  }

  // src/background/util.ts
  var _sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  var _jitterMs = (base, spread = 0.55) => Math.round(base * (1 - spread + Math.random() * spread * 2));
  var _humanGap = (base) => {
    let ms = _jitterMs(base, 0.65);
    if (Math.random() < 0.12) ms += 3e3 + Math.random() * 9e3;
    return Math.max(750, Math.round(ms));
  };
  var _randBetween = (min, max) => Math.round(min + Math.random() * (max - min));
  var _alarmJitter = () => _sleep(15e3 + Math.random() * 12e4);
  async function mapLimit(items, limit, worker) {
    const out = [];
    let next = 0;
    const runners = Array.from({ length: Math.max(1, Math.min(limit, items.length || 1)) }, async () => {
      while (next < items.length) {
        const index = next++;
        out[index] = await worker(items[index], index);
      }
    });
    await Promise.all(runners);
    return out;
  }

  // src/background/tab_selection.ts
  async function autoTabsEnabled() {
    const { ucAutoTabs } = await chrome.storage.local.get("ucAutoTabs");
    return ucAutoTabs !== false;
  }
  var _tabsOpInProgress = false;
  var _tpath = (u) => {
    try {
      return new URL(u).pathname.split("?")[0].replace(/\/$/, "") || "/";
    } catch (e) {
      return "/";
    }
  };
  var _mainWorldHookHostRe = /(^|\.)((instagram|tiktok|strava)\.com|threads\.com|x\.com|twitter\.com|facebook\.com)$/i;
  var SCRAPER_TABS_PINNED_KEY = "ucPinScraperTabs";
  var AUTO_SCRAPER_PLATFORM_IDS = /* @__PURE__ */ new Set(["instagram", "threads", "tiktok", "lemon8", "x", "facebook", "strava", "pinterest", "snapchat", "airbnb", "bluesky", "youtube"]);
  var BROWSER_RESIDENT_TAB_LIMIT = 6;
  var BROWSER_RESIDENT_PLATFORM_IDS = ["x", "instagram", "facebook", "threads", "tiktok", "lemon8", "strava", "pinterest", "snapchat", "airbnb"];
  var BROWSER_ROTATION_PLATFORM_IDS = ["lemon8", "threads", "pinterest", "snapchat", "airbnb", "x"];
  var BROWSER_RESIDENT_FALLBACK_IDS = ["x", "instagram"];
  var SCRAPER_TAB_FAILOVER_KEY = "ucScraperTabFailover";
  var SCRAPER_TAB_QUARANTINE_MS = 30 * 60 * 1e3;
  var SCRAPER_TAB_PROBE_MS = 15 * 60 * 1e3;
  function configTime(value) {
    const parsed = Date.parse(String(value || ""));
    return Number.isFinite(parsed) ? parsed : 0;
  }
  function scraperFailoverProfile(id) {
    return _scrapeConfig && _scrapeConfig.profiles && _scrapeConfig.profiles[id] || {};
  }
  function scraperFailoverRetryAt(profile, now) {
    return Math.max(now + SCRAPER_TAB_QUARANTINE_MS, configTime(profile.tab_retry_at));
  }
  async function scraperFailoverState() {
    try {
      const stored = await chrome.storage.local.get(SCRAPER_TAB_FAILOVER_KEY);
      const value = stored && stored[SCRAPER_TAB_FAILOVER_KEY] || {};
      return {
        residents: Array.isArray(value.residents) ? value.residents.filter((id) => BROWSER_RESIDENT_PLATFORM_IDS.includes(id)) : [],
        evictions: value.evictions && typeof value.evictions === "object" ? value.evictions : {},
        probe: value.probe && BROWSER_RESIDENT_PLATFORM_IDS.includes(value.probe.platform) ? value.probe : null
      };
    } catch (e) {
      return { residents: [], evictions: {}, probe: null };
    }
  }
  async function _adoptExistingResidentTabs(state) {
    if (!state.residents.length) {
      try {
        const existing = selectCanonicalScraperTabRows(await chrome.tabs.query({ url: scraperUrlPatterns() }));
        for (const id of BROWSER_RESIDENT_PLATFORM_IDS) {
          if (state.residents.length >= BROWSER_RESIDENT_TAB_LIMIT) break;
          if (existing.rows.some((row) => row.platform.id === id)) state.residents.push(id);
        }
        return state.residents.length > 0;
      } catch (e) {
      }
    }
    return false;
  }
  async function _rebuildResidentTabs(state, now, eligible, rotationPriority, nonRotationLimit) {
    let changed = false;
    const residents = [];
    let nonRotationResidents = 0;
    for (const id of state.residents) {
      if (residents.includes(id)) {
        changed = true;
        continue;
      }
      const prioritized = rotationPriority.has(id);
      if (eligible(id) && !state.evictions[id] && (prioritized || nonRotationResidents < nonRotationLimit)) {
        residents.push(id);
        if (!prioritized) nonRotationResidents++;
        continue;
      }
      const profile = scraperFailoverProfile(id);
      if (!state.evictions[id]) {
        state.evictions[id] = {
          evicted_at: now,
          reason: String(profile.tab_block_reason || "ineligible"),
          retry_at: scraperFailoverRetryAt(profile, now)
        };
        await log("warn", `scraper tab evicted: ${id} (${state.evictions[id].reason})`);
      }
      changed = true;
    }
    const residentCandidates = [
      ...BROWSER_ROTATION_PLATFORM_IDS.filter((id) => rotationPriority.has(id)),
      ...BROWSER_RESIDENT_PLATFORM_IDS.filter((id) => !rotationPriority.has(id))
    ];
    for (const id of residentCandidates) {
      if (residents.length >= BROWSER_RESIDENT_TAB_LIMIT) break;
      if (eligible(id) && !state.evictions[id] && !residents.includes(id)) {
        residents.push(id);
        if (Object.keys(state.evictions).length) await log("info", `scraper tab replacement selected: ${id}`);
      }
    }
    if (residents.join(",") !== state.residents.join(",")) changed = true;
    return { residents, changed };
  }
  async function _resolveRecoveryProbe(state, now, enabled) {
    let changed = false;
    let probeId = state.probe && state.probe.platform;
    if (probeId) {
      const profile = scraperFailoverProfile(probeId);
      const startedAt = Number(state.probe.started_at || 0);
      const observedAt = configTime(profile.health_checked_at);
      const succeededAt = configTime(profile.last_successful_check_at);
      if (succeededAt > startedAt && profile.tab_eligible !== false) {
        const completedProbeId = probeId;
        delete state.evictions[probeId];
        state.probe = null;
        probeId = null;
        changed = true;
        await log("info", `scraper recovery probe succeeded: ${completedProbeId}`);
      } else if (observedAt > startedAt && profile.tab_eligible === false) {
        state.evictions[probeId] = {
          evicted_at: now,
          reason: String(profile.tab_block_reason || "unhealthy"),
          retry_at: scraperFailoverRetryAt(profile, now)
        };
        state.probe = null;
        await log("warn", `scraper recovery probe re-quarantined: ${probeId} (${state.evictions[probeId].reason})`);
        probeId = null;
        changed = true;
      } else if (now - startedAt >= SCRAPER_TAB_PROBE_MS) {
        state.evictions[probeId] = {
          evicted_at: now,
          reason: "probe_timeout",
          retry_at: scraperFailoverRetryAt(profile, now)
        };
        state.probe = null;
        await log("warn", `scraper recovery probe timed out: ${probeId}`);
        probeId = null;
        changed = true;
      }
    }
    if (!probeId) {
      const candidate = BROWSER_RESIDENT_PLATFORM_IDS.find((id) => {
        const eviction = state.evictions[id];
        const profile = scraperFailoverProfile(id);
        return eviction && Number(eviction.retry_at || 0) <= now && enabled.has(id) && profile.mode !== "manually_paused";
      });
      if (candidate) {
        state.probe = { platform: candidate, started_at: now };
        probeId = candidate;
        changed = true;
        await log("info", `scraper recovery probe started: ${candidate}`);
      }
    }
    return { probeId, changed };
  }
  async function scraperTabSelection() {
    await refreshScrapeConfig();
    const enabled = _scrapeConfig && _scrapeConfig.fail_open !== true && Array.isArray(_scrapeConfig.enabled) ? new Set(_scrapeConfig.enabled.map((id) => String(id).toLowerCase())) : null;
    if (!enabled) {
      return { residentIds: new Set(BROWSER_RESIDENT_FALLBACK_IDS), activeIds: new Set(BROWSER_RESIDENT_FALLBACK_IDS), probeId: null };
    }
    const now = Date.now();
    const state = await scraperFailoverState();
    let changed = false;
    const eligible = (id) => enabled.has(id) && scraperFailoverProfile(id).tab_eligible !== false;
    const rotationPriority = new Set(
      _scrapeConfig.fail_open === true ? [] : BROWSER_ROTATION_PLATFORM_IDS.filter((id) => eligible(id))
    );
    const nonRotationLimit = Math.max(0, BROWSER_RESIDENT_TAB_LIMIT - rotationPriority.size);
    changed = await _adoptExistingResidentTabs(state) || changed;
    const { residents, changed: rebuildChanged } = await _rebuildResidentTabs(state, now, eligible, rotationPriority, nonRotationLimit);
    changed = changed || rebuildChanged;
    state.residents = residents;
    const { probeId, changed: probeChanged } = await _resolveRecoveryProbe(state, now, enabled);
    changed = changed || probeChanged;
    if (changed) await chrome.storage.local.set({ [SCRAPER_TAB_FAILOVER_KEY]: state });
    const residentIds = new Set(state.residents);
    const activeIds = new Set(state.residents);
    if (probeId) activeIds.add(probeId);
    return { residentIds, activeIds, probeId };
  }
  async function scraperTabsPinned() {
    try {
      const stored = await chrome.storage.local.get([SCRAPER_TABS_PINNED_KEY]);
      return stored && stored[SCRAPER_TABS_PINNED_KEY] === true;
    } catch (e) {
      return false;
    }
  }
  function scraperTabRows(tabs) {
    return (tabs || []).map((tab) => ({ tab, platform: platformForTabUrl(tab.url) })).filter((row) => row.platform && row.tab && row.tab.id != null);
  }
  function platformTargetPaths(platform) {
    return platform && platform.url ? [_tpath(platform.url)] : [];
  }
  function canonicalTabKey(row) {
    const platform = row && row.platform;
    return platform && platform.id ? platform.id : null;
  }
  function canonicalTabScore(row) {
    const tab = row && row.tab ? row.tab : {};
    const path = _tpath(tab.url || "");
    const targets = platformTargetPaths(row && row.platform);
    let score = 0;
    if (tab.status === "complete") score += 50;
    if (!tab.discarded) score += 20;
    if (tab.active) score += 10;
    if (targets.some((want) => path === want)) score += 8;
    else if (targets.some((want) => want !== "/" && path.startsWith(want))) score += 4;
    return score;
  }
  function selectCanonicalScraperTabRows(tabs) {
    const rows = scraperTabRows(tabs);
    const byKey = /* @__PURE__ */ new Map();
    const duplicateRows = [];
    let skipped = 0;
    for (const row of rows) {
      const key = canonicalTabKey(row);
      if (!key) continue;
      const cur = byKey.get(key);
      if (!cur) {
        byKey.set(key, row);
        continue;
      }
      const rowScore = canonicalTabScore(row);
      const curScore = canonicalTabScore(cur);
      const rowId = Number(row.tab && row.tab.id);
      const curId = Number(cur.tab && cur.tab.id);
      if (rowScore > curScore || rowScore === curScore && rowId < curId) {
        duplicateRows.push(cur);
        byKey.set(key, row);
      } else {
        duplicateRows.push(row);
      }
      skipped++;
    }
    const selected = Array.from(byKey.values()).sort((a, b) => {
      const ak = canonicalTabKey(a) || "";
      const bk = canonicalTabKey(b) || "";
      return ak.localeCompare(bk);
    });
    return { rows: selected, seen: rows.length, skipped, duplicateRows };
  }
  async function closeDuplicateScraperTabRows(rows, reason) {
    let closed = 0;
    let errors = 0;
    for (const row of rows || []) {
      const id = Number(row && row.tab && row.tab.id);
      if (!Number.isFinite(id)) continue;
      try {
        await chrome.tabs.remove(id);
        closed++;
      } catch (e) {
        errors++;
      }
    }
    if (closed || errors) {
      await log("info", `closed ${closed} duplicate scraper tab(s), ${errors} close error(s) (${reason})`);
    }
    return { closed, errors };
  }
  function isExtensionControlTabUrl(url) {
    try {
      const u = new URL(String(url || ""));
      return u.protocol === "chrome-extension:" && u.pathname === "/tabs.html";
    } catch (e) {
      return false;
    }
  }
  function isBlankStartupTab(tab) {
    const url = String(tab && tab.url || "");
    return (url === "about:blank" || url === "chrome://newtab/") && !tab.active;
  }
  async function closeDuplicateExtensionControlTabs(reason) {
    let closed = 0;
    let unpinned = 0;
    let errors = 0;
    try {
      const tabs = await chrome.tabs.query({}) || [];
      const controls = tabs.filter((tab) => tab && tab.id != null && isExtensionControlTabUrl(tab.url)).sort((a, b) => {
        const aCurrent = String(a.url || "").startsWith(chrome.runtime.getURL("tabs.html"));
        const bCurrent = String(b.url || "").startsWith(chrome.runtime.getURL("tabs.html"));
        if (aCurrent !== bCurrent) return aCurrent ? -1 : 1;
        const aExact = a.url === chrome.runtime.getURL("tabs.html");
        const bExact = b.url === chrome.runtime.getURL("tabs.html");
        if (aExact !== bExact) return aExact ? -1 : 1;
        if (a.active !== b.active) return a.active ? -1 : 1;
        return Number(a.id) - Number(b.id);
      });
      const keepId = controls.length ? controls[0].id : null;
      for (const tab of controls) {
        if (tab.id === keepId) {
          if (tab.pinned) {
            try {
              await chrome.tabs.update(tab.id, { pinned: false });
              unpinned++;
            } catch (e) {
              errors++;
            }
          }
          continue;
        }
        try {
          await chrome.tabs.remove(tab.id);
          closed++;
        } catch (e) {
          errors++;
        }
      }
      if (keepId != null) {
        for (const tab of tabs.filter(isBlankStartupTab)) {
          try {
            await chrome.tabs.remove(tab.id);
            closed++;
          } catch (e) {
            errors++;
          }
        }
      }
    } catch (e) {
      errors++;
    }
    if (closed || unpinned || errors) {
      await log("info", `extension control cleanup: ${closed} closed, ${unpinned} unpinned, ${errors} error(s) (${reason})`);
    }
    return { closed, unpinned, errors };
  }
  async function browserTabBudgetSnapshot() {
    const pinScraperTabs = await scraperTabsPinned();
    const tabSelection = await scraperTabSelection();
    const { residentIds, activeIds, probeId } = tabSelection;
    const violations = [];
    const counts = {
      extension_control_tabs: 0,
      blank_tabs: 0,
      scraper_tabs: 0,
      resident_scraper_tabs: 0,
      probe_scraper_tabs: 0,
      pinned_scraper_tabs: 0,
      pinned_control_tabs: 0,
      per_platform: {}
    };
    let tabs = [];
    try {
      tabs = await chrome.tabs.query({}) || [];
    } catch (e) {
      return {
        ok: false,
        violations: [{ kind: "tab_query_failed", detail: String(e && e.message ? e.message : e) }],
        counts,
        pin_scraper_tabs: pinScraperTabs,
        expanded_platform_tabs: false,
        extension_version: extensionVersion()
      };
    }
    const controls = tabs.filter((tab) => tab && tab.id != null && isExtensionControlTabUrl(tab.url));
    const blanks = tabs.filter(isBlankStartupTab);
    const rows = scraperTabRows(tabs);
    const selection = selectCanonicalScraperTabRows(tabs);
    counts.extension_control_tabs = controls.length;
    counts.blank_tabs = blanks.length;
    counts.scraper_tabs = rows.length;
    for (const tab of controls) {
      if (tab.pinned) counts.pinned_control_tabs++;
    }
    for (const row of rows) {
      const pid = row.platform.id;
      counts.per_platform[pid] = (counts.per_platform[pid] || 0) + 1;
      if (row.tab && row.tab.pinned) counts.pinned_scraper_tabs++;
      if (residentIds.has(pid)) counts.resident_scraper_tabs++;
      if (probeId === pid) counts.probe_scraper_tabs++;
    }
    if (controls.length !== 1) {
      violations.push({
        kind: controls.length === 0 ? "extension_control_tab_missing" : "extension_control_tab_count",
        count: controls.length,
        expected: 1
      });
    }
    if (selection.duplicateRows.length) {
      violations.push({
        kind: "duplicate_scraper_tabs",
        count: selection.duplicateRows.length
      });
    }
    for (const p of scraperPlatforms()) {
      const count = counts.per_platform[p.id] || 0;
      const allowed = 1;
      if (count > allowed) {
        violations.push({
          kind: "scraper_tab_budget_exceeded",
          platform: p.id,
          count,
          allowed
        });
      }
    }
    if (counts.resident_scraper_tabs > BROWSER_RESIDENT_TAB_LIMIT) {
      violations.push({
        kind: "resident_scraper_tab_budget_exceeded",
        count: counts.resident_scraper_tabs,
        allowed: BROWSER_RESIDENT_TAB_LIMIT
      });
    }
    if (counts.probe_scraper_tabs > 1 || counts.probe_scraper_tabs && !probeId) {
      violations.push({ kind: "recovery_probe_tab_budget_exceeded", count: counts.probe_scraper_tabs, allowed: 1 });
    }
    for (const row of rows) {
      if (!activeIds.has(row.platform.id)) {
        violations.push({ kind: "inactive_scraper_tab_open", platform: row.platform.id });
      }
    }
    if (blanks.length) {
      violations.push({ kind: "blank_startup_tabs", count: blanks.length, allowed: 0 });
    }
    if (!pinScraperTabs && counts.pinned_scraper_tabs) {
      violations.push({
        kind: "pinned_scraper_tabs_without_opt_in",
        count: counts.pinned_scraper_tabs,
        storage_key: SCRAPER_TABS_PINNED_KEY
      });
    }
    if (counts.pinned_control_tabs) {
      violations.push({ kind: "pinned_extension_control_tabs", count: counts.pinned_control_tabs, allowed: 0 });
    }
    return {
      ok: violations.length === 0,
      violations,
      counts,
      active_probe: probeId,
      pin_scraper_tabs: pinScraperTabs,
      expanded_platform_tabs: false,
      extension_version: extensionVersion()
    };
  }
  async function assertBrowserTabBudget(reason) {
    const snapshot = await browserTabBudgetSnapshot();
    if (!snapshot.ok) {
      await log("warn", `browser tab budget violation (${reason || "check"}): ${JSON.stringify(snapshot.violations.slice(0, 8))}`);
    }
    return snapshot;
  }
  function shouldNormalizeSingleFeedTab(p, tab, reason) {
    if (!p || !tab || !tab.url) return false;
    const NORMALIZE_PLATFORMS = /* @__PURE__ */ new Set(["instagram", "threads", "tiktok", "x", "facebook", "strava", "lemon8"]);
    if (!NORMALIZE_PLATFORMS.has(p.id)) return false;
    try {
      const u = new URL(tab.url);
      if (u.searchParams.has("failedScript")) return true;
    } catch (e) {
      if (/[?&]failedScript(?:=|&|$)/i.test(String(tab.url || ""))) return true;
    }
    const path = _tpath(tab.url);
    const homePath = _tpath(p.url);
    if (path === homePath || path.startsWith(homePath + "/")) return false;
    return /^(manual_extension_reload|startup|installed|watchdog)$/.test(String(reason || ""));
  }
  async function scraperGroupHint() {
    try {
      const patterns = scraperUrlPatterns();
      if (!patterns.length) return null;
      const tabs = await chrome.tabs.query({ url: patterns }) || [];
      const counts = /* @__PURE__ */ new Map();
      for (const t of tabs) {
        const gid2 = Number(t.groupId);
        const wid2 = Number(t.windowId);
        if (!Number.isFinite(gid2) || gid2 < 0 || !Number.isFinite(wid2)) continue;
        const key = gid2 + "|" + wid2;
        counts.set(key, (counts.get(key) || 0) + 1);
      }
      if (!counts.size) return null;
      let bestKey = null, bestCount = 0;
      for (const [k, c] of counts.entries()) {
        if (c > bestCount) {
          bestKey = k;
          bestCount = c;
        }
      }
      const [gid, wid] = bestKey.split("|").map(Number);
      return { groupId: gid, windowId: wid };
    } catch (e) {
      return null;
    }
  }
  async function canonicalScraperWindowId() {
    try {
      const vote = (tabs) => {
        const counts = /* @__PURE__ */ new Map();
        for (const t of tabs || []) {
          const wid = Number(t && t.windowId);
          if (!Number.isFinite(wid)) continue;
          counts.set(wid, (counts.get(wid) || 0) + 1);
        }
        let best = null, bestCount = 0;
        for (const [wid, c] of counts.entries()) {
          if (c > bestCount || c === bestCount && (best == null || wid < best)) {
            best = wid;
            bestCount = c;
          }
        }
        return best;
      };
      const patterns = scraperUrlPatterns();
      const scraperTabs = patterns.length ? await chrome.tabs.query({ url: patterns }) : [];
      const fromScraper = vote(scraperTabs);
      if (fromScraper != null) return fromScraper;
      const fromAll = vote(await chrome.tabs.query({}));
      if (fromAll != null) return fromAll;
      const wins = await chrome.windows.getAll({ type: "normal" }) || [];
      const ids = wins.map((w) => Number(w && w.id)).filter(Number.isFinite);
      return ids.length ? Math.min(...ids) : null;
    } catch (e) {
      return null;
    }
  }
  async function createTabInSocialGroup(createOptions, hint) {
    const groupHint = hint === void 0 ? await scraperGroupHint() : hint;
    const opts = { ...createOptions };
    if (groupHint && Number.isFinite(groupHint.windowId)) opts.windowId = groupHint.windowId;
    else {
      const wid = await canonicalScraperWindowId();
      if (wid != null) opts.windowId = wid;
    }
    const created = await chrome.tabs.create(opts);
    if (groupHint && Number.isFinite(groupHint.groupId) && created && created.id != null) {
      try {
        await chrome.tabs.group({ tabIds: [created.id], groupId: groupHint.groupId });
      } catch (e) {
      }
    }
    return created;
  }
  async function setScraperTabPinnedState(tab, shouldPin) {
    if (!tab || tab.id == null || tab.pinned === shouldPin) return false;
    try {
      await chrome.tabs.update(tab.id, { pinned: shouldPin });
      return true;
    } catch (e) {
      return false;
    }
  }
  async function ensureScraperTabsOpen(reason, options = {}) {
    const force = !!options.force;
    if (!await autoTabsEnabled() && !force || _tabsOpInProgress) return;
    _tabsOpInProgress = true;
    let opened = 0, closed = 0, navigated = 0;
    const groupHint = await scraperGroupHint();
    const pinScraperTabs = await scraperTabsPinned();
    const { activeIds } = await scraperTabSelection();
    try {
      await closeDuplicateExtensionControlTabs(`ensure:${reason || "tabs"}`).catch(() => {
      });
      for (const p of scraperPlatforms()) {
        const tabs = await chrome.tabs.query({ url: platformUrlPatterns(p) }) || [];
        if (!activeIds.has(p.id)) {
          for (const tab of tabs) {
            try {
              await chrome.tabs.remove(tab.id);
              closed++;
            } catch (e) {
            }
          }
          continue;
        }
        if (tabs.length === 0) {
          try {
            await createTabInSocialGroup({ url: p.url, pinned: pinScraperTabs, active: false }, groupHint);
            opened++;
            await _sleep(_humanGap(3e3));
          } catch (e) {
          }
          continue;
        }
        const selection = selectCanonicalScraperTabRows(tabs);
        const keep = selection.rows[0] && selection.rows[0].tab ? selection.rows[0].tab : tabs[0];
        try {
          await setScraperTabPinnedState(keep, pinScraperTabs);
        } catch (e) {
        }
        if (shouldNormalizeSingleFeedTab(p, keep, reason)) {
          try {
            await chrome.tabs.update(keep.id, { url: p.url });
            navigated++;
            await _sleep(_humanGap(3e3));
          } catch (e) {
          }
        }
        for (const tab of tabs) {
          if (tab.id === keep.id) continue;
          try {
            await chrome.tabs.remove(tab.id);
            closed++;
          } catch (e) {
          }
        }
      }
      if (opened || closed || navigated) await log("info", `tabs: +${opened} opened, ${closed} inactive/duplicate tab(s) closed, ${navigated} canonicalized (${reason})`);
      await assertBrowserTabBudget(`ensure:${reason || "tabs"}`).catch(() => {
      });
    } finally {
      _tabsOpInProgress = false;
    }
  }
  async function refreshScraperTabs(options = {}) {
    if (_tabsOpInProgress) return { ok: false, reason: "tabs_operation_in_progress", reloaded: 0, errors: 0 };
    if (!options.force && !await autoTabsEnabled()) return { ok: false, reason: "auto_tabs_disabled", reloaded: 0, errors: 0 };
    _tabsOpInProgress = true;
    const bypassCache = !!options.bypassCache;
    const reason = options.reason || "refresh";
    const requestedGapMs = Number(options.gapMs);
    const gapMs = Number.isFinite(requestedGapMs) && requestedGapMs >= 250 ? requestedGapMs : 8e3;
    const pinScraperTabs = await scraperTabsPinned();
    const { activeIds } = await scraperTabSelection();
    let reloaded = 0;
    let errors = 0;
    let pinStateChanged = 0;
    try {
      const controlCleanup = await closeDuplicateExtensionControlTabs(`refresh:${reason}`).catch(() => ({ errors: 1 }));
      errors += Number(controlCleanup && controlCleanup.errors || 0);
      const allTabs = await chrome.tabs.query({ url: scraperUrlPatterns() });
      const selection = selectCanonicalScraperTabRows(allTabs);
      const closed = await closeDuplicateScraperTabRows([
        ...selection.duplicateRows,
        ...selection.rows.filter((row) => !activeIds.has(row.platform.id))
      ], `refresh:${reason}`);
      errors += closed.errors;
      const tabs = selection.rows.filter((row) => activeIds.has(row.platform.id)).map((row) => row.tab);
      for (const t of tabs || []) {
        try {
          if (await setScraperTabPinnedState(t, pinScraperTabs)) pinStateChanged++;
          await chrome.tabs.reload(t.id, { bypassCache });
          reloaded++;
          await _sleep(_humanGap(gapMs));
        } catch (e) {
          errors++;
        }
      }
      const mode = bypassCache ? "hard-refreshed" : "auto-refreshed";
      await log("info", `${mode} ${tabs ? tabs.length : 0}/${selection.seen} canonical scraper tab(s), closed ${closed.closed}/${selection.skipped} duplicate(s), normalized pin state on ${pinStateChanged}, staggered ${gapMs}ms \u2192 loop respawns fresh (${reason})`);
      const tabBudget = await assertBrowserTabBudget(`refresh:${reason}`).catch(() => null);
      return { ok: true, reloaded, errors, tabs: tabs ? tabs.length : 0, totalTabs: selection.seen, skippedDuplicates: selection.skipped, closedDuplicates: closed.closed, pinStateChanged, tabBudget };
    } finally {
      _tabsOpInProgress = false;
    }
  }

  // src/background/page_recovery.ts
  var PAGE_RECOVERY_PREFIX = "uc-page-recovery:";
  var PAGE_RECOVERY_STATE_KEY = "ucPageRecovery";
  var PAGE_RECOVERY_MAX_ATTEMPTS = 3;
  var PAGE_RECOVERY_STATE_TTL_MS = 60 * 60 * 1e3;
  var PAGE_RECOVERY_LIMIT_COOLDOWN_MS = 30 * 60 * 1e3;
  var PAGE_RECOVERY_LIMIT_COOLDOWN_MS_BY_PLATFORM = {
    x: 10 * 60 * 1e3
  };
  var PAGE_RECOVERY_DELAY_WINDOWS_MS = [
    [45e3, 15e4],
    [24e4, 48e4],
    [72e4, 12e5]
  ];
  function scraperPlatforms() {
    return (globalThis.UC_PLATFORMS || []).filter((p) => p.scraper && AUTO_SCRAPER_PLATFORM_IDS.has(p.id));
  }
  function platformHosts(p) {
    const hosts = [p && p.host, ...p && p.aliasHosts || []].filter(Boolean).map((host) => String(host).trim().toLowerCase().replace(/^www\./, "")).filter(Boolean);
    return Array.from(new Set(hosts.flatMap((host) => [host, `www.${host}`])));
  }
  function platformUrlPatterns(p) {
    return platformHosts(p).map((host) => `https://${host}/*`);
  }
  function scraperUrlPatterns() {
    return scraperPlatforms().flatMap(platformUrlPatterns);
  }
  function platformById(id) {
    return scraperPlatforms().find((p) => p.id === id) || null;
  }
  function pageRecoveryAlarm(tabId) {
    return PAGE_RECOVERY_PREFIX + String(tabId);
  }
  function normalizeRecoveryUrl(url) {
    try {
      const u = new URL(url || "");
      return u.origin + u.pathname.replace(/\/$/, "");
    } catch (e) {
      return String(url || "").split("#")[0].split("?")[0];
    }
  }
  async function pageRecoveryState() {
    const { [PAGE_RECOVERY_STATE_KEY]: cur = {} } = await chrome.storage.local.get(PAGE_RECOVERY_STATE_KEY);
    const state = cur && typeof cur === "object" ? cur : {};
    const now = Date.now();
    let changed = false;
    for (const [key, rec] of Object.entries(state)) {
      const lastSeenAt = Number(rec && rec.lastSeenAt || 0);
      if (!lastSeenAt || now - lastSeenAt > PAGE_RECOVERY_STATE_TTL_MS) {
        delete state[key];
        changed = true;
      }
    }
    if (changed) await savePageRecoveryState(state);
    return state;
  }
  async function savePageRecoveryState(state) {
    await chrome.storage.local.set({ [PAGE_RECOVERY_STATE_KEY]: state || {} });
  }
  async function clearPageRecoveryState(reason) {
    try {
      await chrome.storage.local.remove(PAGE_RECOVERY_STATE_KEY);
    } catch (e) {
    }
    try {
      const alarms = await chrome.alarms.getAll();
      for (const alarm of alarms || []) {
        if (alarm && alarm.name && alarm.name.startsWith(PAGE_RECOVERY_PREFIX)) {
          await chrome.alarms.clear(alarm.name);
        }
      }
    } catch (e) {
    }
    await log("info", `page recovery state reset (${reason})`);
  }
  function shouldResetPageRecoveryForStartup(reason) {
    return /^(installed|manual_extension_reload|version_changed)$/i.test(String(reason || ""));
  }
  async function clearPageRecoveryForTab(tabId, reason) {
    if (tabId == null) return;
    const state = await pageRecoveryState();
    const prefix = String(tabId) + ":";
    let changed = false;
    for (const key of Object.keys(state)) {
      if (key.startsWith(prefix)) {
        delete state[key];
        changed = true;
      }
    }
    if (changed) {
      try {
        await chrome.alarms.clear(pageRecoveryAlarm(tabId));
      } catch (e) {
      }
      await savePageRecoveryState(state);
      if (reason) await log("info", `page recovery cleared for tab ${tabId} (${reason})`);
    }
  }
  async function recordPageHealth(base, msg, sender, extra = {}) {
    try {
      const result = await postJsonWithTimeout(base + "/social/browser-heartbeat", withExtensionVersion({
        platform: msg.platform,
        label: msg.label || msg.platform,
        running: true,
        url: msg.url || sender && sender.tab && sender.tab.url || null,
        tab_id: sender && sender.tab ? sender.tab.id : null,
        health_status: msg.status || "unknown",
        health_reason: msg.reason || null,
        page_title: msg.title || null,
        text_sample: msg.sample || null,
        content_counts: msg.content_counts || null,
        cycle_reason: msg.cycle_reason || null,
        cycle_targets: msg.cycle_targets ?? null,
        cycle_saved: msg.cycle_saved ?? null,
        cycle_discovered: msg.cycle_discovered ?? null,
        cycle_error: msg.cycle_error || null,
        cooldown_left_ms: msg.cooldown_left_ms ?? null,
        loop_running: msg.loop_running ?? null,
        one_shot_running: msg.one_shot_running ?? null,
        one_shot_age_ms: msg.one_shot_age_ms ?? null,
        scrape_pass_running: msg.scrape_pass_running ?? null,
        scrape_pass_age_ms: msg.scrape_pass_age_ms ?? null,
        scrape_pass_reason: msg.scrape_pass_reason ?? null,
        stale_after_ms: msg.stale_after_ms ?? null,
        one_shot_timeout: msg.one_shot_timeout ?? null,
        timeout_ms: msg.timeout_ms ?? null,
        ...extra
      }), SCRAPER_HEARTBEAT_TIMEOUT_MS);
      const tab = sender && sender.tab ? sender.tab : null;
      const platform = platformById(msg.platform) || { id: msg.platform, label: msg.label || msg.platform };
      await scheduleMaybeForceScrapeCycle(tab, platform, result && result.body, msg.reason || msg.status || "page_health", base);
    } catch (e) {
    }
  }
  function recoveryDelayMs(attempt, platformId) {
    const windows = platformId === "x" ? [
      [8e3, 2e4],
      [45e3, 9e4],
      [12e4, 24e4]
    ] : PAGE_RECOVERY_DELAY_WINDOWS_MS;
    const idx = Math.min(windows.length - 1, Math.max(0, attempt - 1));
    const win = windows[idx];
    return _randBetween(win[0], win[1]);
  }
  function recoveryLimitCooldownMs(platformId) {
    return PAGE_RECOVERY_LIMIT_COOLDOWN_MS_BY_PLATFORM[platformId] || PAGE_RECOVERY_LIMIT_COOLDOWN_MS;
  }
  async function schedulePageRecovery(base, msg, sender) {
    const tab = sender && sender.tab;
    if (!tab || tab.id == null) return { ok: false, reason: "no_sender_tab" };
    const platform = platformById(msg.platform);
    if (!platform) return { ok: false, reason: "unknown_platform" };
    const url = msg.url || tab.url || "";
    const current = normalizeRecoveryUrl(url);
    const state = await pageRecoveryState();
    const key = `${tab.id}:${platform.id}`;
    const prev = state[key] || {};
    const samePage = prev.url === current;
    let attempts = samePage ? Number(prev.attempts || 0) : 0;
    const now = Date.now();
    const limitUntil = samePage ? Number(prev.limitUntil || 0) : 0;
    if (limitUntil && now < limitUntil) {
      const delay2 = Math.max(0, limitUntil - now);
      await recordPageHealth(base, msg, sender, {
        recovery_scheduled: false,
        recovery_attempt: attempts,
        recovery_limit: true,
        recovery_delay_ms: delay2
      });
      return {
        ok: true,
        scheduled: false,
        reason: "attempt_limit_cooling",
        attempt: attempts,
        cooldown_mins: Math.ceil(delay2 / 6e4)
      };
    }
    if (limitUntil && now >= limitUntil) {
      attempts = 0;
    }
    if (prev.nextAt && now < prev.nextAt && samePage) {
      const delay2 = Math.max(0, prev.nextAt - now);
      await recordPageHealth(base, msg, sender, {
        recovery_scheduled: true,
        recovery_pending: true,
        recovery_attempt: attempts,
        recovery_delay_ms: delay2
      });
      return { ok: true, scheduled: true, pending: true, attempt: attempts, delay_ms: delay2 };
    }
    if (attempts >= PAGE_RECOVERY_MAX_ATTEMPTS) {
      const cooldownMs = recoveryLimitCooldownMs(platform.id);
      state[key] = { ...prev, url: current, lastSeenAt: now, limitLogged: true, limitUntil: now + cooldownMs };
      await savePageRecoveryState(state);
      if (!prev.limitLogged) {
        await log("warn", `${platform.label} page recovery hit attempt limit on tab ${tab.id}; cooling instead of reload loop`);
      }
      await recordPageHealth(base, msg, sender, {
        recovery_scheduled: false,
        recovery_attempt: attempts,
        recovery_limit: true,
        recovery_delay_ms: cooldownMs
      });
      return { ok: true, scheduled: false, reason: "attempt_limit", attempt: attempts, cooldown_mins: Math.ceil(cooldownMs / 6e4) };
    }
    attempts += 1;
    const delay = recoveryDelayMs(attempts, platform.id);
    state[key] = {
      url: current,
      platform: platform.id,
      attempt: attempts,
      attempts,
      nextAt: now + delay,
      lastSeenAt: now,
      reason: msg.reason || "recoverable_error_shell",
      title: msg.title || ""
    };
    await savePageRecoveryState(state);
    await chrome.alarms.create(pageRecoveryAlarm(tab.id), { when: now + delay });
    await log("warn", `${platform.label} page looks stuck (${msg.reason || "error shell"}); reload scheduled in ${Math.round(delay / 1e3)}s (attempt ${attempts}/${PAGE_RECOVERY_MAX_ATTEMPTS})`);
    await recordPageHealth(base, msg, sender, {
      recovery_scheduled: true,
      recovery_attempt: attempts,
      recovery_delay_ms: delay
    });
    return { ok: true, scheduled: true, attempt: attempts, delay_ms: delay };
  }
  async function runPageRecovery(tabId) {
    const state = await pageRecoveryState();
    const prefix = String(tabId) + ":";
    const key = Object.keys(state).find((k) => k.startsWith(prefix));
    if (!key) return;
    const rec = state[key] || {};
    try {
      const tab = await chrome.tabs.get(Number(tabId));
      const current = normalizeRecoveryUrl(tab && tab.url);
      if (!tab || current !== rec.url) {
        delete state[key];
        await savePageRecoveryState(state);
        await log("info", `page recovery skipped for tab ${tabId}; tab moved away`);
        return;
      }
      const platform = platformById(rec.platform);
      const navTarget = platform ? hardRefreshNavigationUrl(platform, tab.url, Date.now()) : null;
      if (navTarget) {
        await chrome.tabs.update(Number(tabId), { url: navTarget });
        state[key] = { ...rec, nextAt: 0, lastReloadAt: Date.now(), lastNavTo: navTarget };
        await savePageRecoveryState(state);
        await log("warn", `page recovery navigated tab ${tabId} to ${navTarget} (${rec.platform || "scraper"}, attempt ${rec.attempts || rec.attempt || 1})`);
        return;
      }
      await chrome.tabs.reload(Number(tabId), { bypassCache: true });
      state[key] = { ...rec, nextAt: 0, lastReloadAt: Date.now() };
      await savePageRecoveryState(state);
      await log("warn", `page recovery reloaded tab ${tabId} (${rec.platform || "scraper"}, attempt ${rec.attempts || rec.attempt || 1})`);
    } catch (e) {
      delete state[key];
      await savePageRecoveryState(state);
    }
  }

  // src/background/status.ts
  async function setStatus(patch) {
    const { ucStatus = {} } = await chrome.storage.local.get("ucStatus");
    await chrome.storage.local.set({ ucStatus: { ...ucStatus, ...patch } });
  }
  async function getStatus() {
    const { ucStatus = {} } = await chrome.storage.local.get("ucStatus");
    return ucStatus;
  }

  // src/background/heartbeat.ts
  var SCRAPER_HEARTBEAT_TIMEOUT_MS = 12e3;
  var SCRAPER_HEARTBEAT_CONCURRENCY = 3;
  function extensionVersion() {
    return chrome.runtime.getManifest && chrome.runtime.getManifest().version || null;
  }
  function withExtensionVersion(payload) {
    return { ...payload, extension_version: extensionVersion() };
  }
  async function reportBridgeHeartbeat(reason) {
    const base = await ingestBase();
    const payload = withExtensionVersion({
      platform: "bridge",
      label: "UnifiedCollector Bridge",
      running: true,
      tab_id: "service_worker",
      url: "chrome-extension://" + chrome.runtime.id + "/background.js",
      health_status: "service_worker_active",
      health_reason: reason || "startup"
    });
    try {
      const result = await postJsonWithTimeout(base + "/social/browser-heartbeat", payload);
      const body = parseHeartbeatResponseBody(result && result.body);
      await maybeAutoReloadExtension(
        base,
        null,
        { id: "bridge", label: "UnifiedCollector Bridge" },
        body,
        reason || "bridge_heartbeat"
      );
      await setStatus({
        lastBridgeHeartbeatOkAt: Date.now(),
        lastBridgeHeartbeatError: null,
        lastBridgeHeartbeatBase: base,
        lastBridgeHeartbeatReason: reason || "startup"
      });
    } catch (e) {
      const err = String(e && e.message ? e.message : e);
      await setStatus({
        lastBridgeHeartbeatFailAt: Date.now(),
        lastBridgeHeartbeatError: err,
        lastBridgeHeartbeatBase: base,
        lastBridgeHeartbeatReason: reason || "startup"
      });
      await log("warn", `browser heartbeat failed to reach ${base}: ${err}`);
    }
  }
  async function sendManualIngestProbe() {
    const base = await ingestBase();
    const payload = withExtensionVersion({
      platform: "bridge",
      label: "UnifiedCollector Bridge",
      running: true,
      tab_id: "manual_test",
      url: "chrome-extension://" + chrome.runtime.id + "/tabs.html",
      health_status: "manual_ingest_probe",
      health_reason: "tabs_page_test"
    });
    try {
      const { response: r } = await postJsonWithTimeout(base + "/social/browser-heartbeat", payload, 6e3);
      await setStatus({ lastManualIngestProbeAt: Date.now(), lastManualIngestProbeOk: true, lastManualIngestProbeError: null });
      await log("info", `manual ingest probe ok (${base})`);
      return { ok: true, status: r.status, base };
    } catch (e) {
      const err = String(e && e.message ? e.message : e);
      await setStatus({ lastManualIngestProbeAt: Date.now(), lastManualIngestProbeOk: false, lastManualIngestProbeError: err });
      await log("error", `manual ingest probe failed: ${err}`);
      return { ok: false, error: err, base };
    }
  }
  function platformForTabUrl(url) {
    let host = "";
    try {
      host = new URL(url || "").host;
    } catch (e) {
      return null;
    }
    return scraperPlatforms().find((p) => platformHosts(p).includes(host)) || null;
  }
  async function reportScraperTabHeartbeats(reason) {
    const base = await ingestBase();
    let seen = 0;
    let sent = 0;
    let failed = 0;
    let lastError = null;
    let canonical = 0;
    let skipped = 0;
    try {
      const allTabs = await chrome.tabs.query({ url: scraperUrlPatterns() });
      const selection = selectCanonicalScraperTabRows(allTabs);
      const activeIds = (await scraperTabSelection()).activeIds;
      const tabs = selection.rows.filter((row) => activeIds.has(row.platform.id));
      seen = selection.seen;
      canonical = tabs.length;
      skipped = selection.skipped;
      await mapLimit(tabs, SCRAPER_HEARTBEAT_CONCURRENCY, async ({ tab, platform }) => {
        try {
          const result = await postJsonWithTimeout(base + "/social/browser-heartbeat", withExtensionVersion({
            platform: platform.id,
            label: platform.label,
            running: true,
            tab_id: tab.id,
            url: tab.url || null,
            health_status: "background_tab_seen",
            health_reason: reason || "background_watchdog",
            page_title: tab.title || null
          }), SCRAPER_HEARTBEAT_TIMEOUT_MS);
          await scheduleMaybeForceScrapeCycle(tab, platform, result && result.body, reason || "background_watchdog", base);
          sent++;
        } catch (e) {
          failed++;
          lastError = String(e && e.message ? e.message : e);
        }
      });
    } catch (e) {
      lastError = String(e && e.message ? e.message : e);
    }
    await setStatus({
      lastScraperHeartbeatAt: Date.now(),
      lastScraperHeartbeatSeen: seen,
      lastScraperHeartbeatSent: sent,
      lastScraperHeartbeatFailed: failed,
      lastScraperHeartbeatCanonical: canonical,
      lastScraperHeartbeatSkippedDuplicates: skipped,
      lastScraperHeartbeatError: lastError,
      lastScraperHeartbeatBase: base,
      lastScraperHeartbeatReason: reason || "background_watchdog"
    });
    if (failed || lastError) {
      await log("warn", `scraper heartbeat delivery: ${sent}/${seen} sent to ${base}${lastError ? " (" + lastError + ")" : ""}`);
    }
    await reportScraperHeartbeatSummary(base, reason, { seen, sent, failed, canonical, skipped, lastError }).catch(() => {
    });
  }
  async function reportScraperHeartbeatSummary(base, reason, summary) {
    const seen = Number(summary && summary.seen || 0);
    const sent = Number(summary && summary.sent || 0);
    const failed = Number(summary && summary.failed || 0);
    const lastError = summary && summary.lastError ? String(summary.lastError).slice(0, 240) : null;
    const healthStatus = seen <= 0 ? "scraper_tabs_missing" : failed > 0 || sent <= 0 ? "scraper_heartbeat_degraded" : "scraper_heartbeat_ok";
    try {
      await postJsonWithTimeout(base + "/social/browser-heartbeat", withExtensionVersion({
        platform: "bridge",
        label: "UnifiedCollector Bridge",
        running: true,
        tab_id: "scraper_tabs",
        url: "chrome-extension://" + chrome.runtime.id + "/background.js",
        health_status: healthStatus,
        health_reason: reason || "background_watchdog",
        scraper_tabs_seen: seen,
        scraper_tabs_sent: sent,
        scraper_tabs_failed: failed,
        scraper_tabs_canonical: Number(summary && summary.canonical || 0),
        scraper_tabs_skipped: Number(summary && summary.skipped || 0),
        scraper_heartbeat_error: lastError
      }), SCRAPER_HEARTBEAT_TIMEOUT_MS);
      await setStatus({
        lastBridgeHeartbeatOkAt: Date.now(),
        lastBridgeHeartbeatError: null,
        lastBridgeHeartbeatBase: base,
        lastBridgeHeartbeatReason: reason || "scraper_heartbeat_summary"
      });
    } catch (e) {
      await setStatus({
        lastBridgeHeartbeatFailAt: Date.now(),
        lastBridgeHeartbeatError: String(e && e.message ? e.message : e),
        lastBridgeHeartbeatBase: base,
        lastBridgeHeartbeatReason: reason || "scraper_heartbeat_summary"
      });
      throw e;
    }
  }

  // src/background/loops.ts
  var KICK_DEBOUNCE_MS = 3e4;
  async function ensureLoops(reason) {
    const forceCycle = /browser_content_stale|manual|scrape|tabs_page|stale/i.test(reason || "");
    const allTabs = await chrome.tabs.query({ url: scraperUrlPatterns() });
    const selection = selectCanonicalScraperTabRows(allTabs);
    await closeDuplicateScraperTabRows(selection.duplicateRows, `ensure_loops:${reason || "nudge"}`);
    const { activeIds } = await scraperTabSelection();
    const tabs = selection.rows.filter((row) => activeIds.has(row.platform.id)).map((row) => row.tab);
    if (!selection.seen) {
      await log("warn", `no scraper tab open \u2014 paused (${reason}). Open one via \u{1F5C2} Manage social tabs.`);
      await setStatus({ loopRunning: false });
      return false;
    }
    for (const t of tabs) {
      try {
        const host = new URL(t.url || "").hostname;
        if (_mainWorldHookHostRe.test(host) && chrome.scripting && chrome.scripting.executeScript) {
          await chrome.scripting.executeScript({
            target: { tabId: t.id, allFrames: false },
            files: ["dist/inject.js"],
            world: "MAIN"
          });
        }
      } catch (e) {
        const error = String(e && e.message ? e.message : e);
        const browserErrorDocument = /chrome-error:\/\/|chromewebdata/i.test(error);
        await log(
          browserErrorDocument ? "info" : "warn",
          `${browserErrorDocument ? "page hook injection skipped on browser error page" : "page hook inject failed"} for tab ${t.id}: ${error}`
        );
      }
      try {
        await sendTabMessageWithTimeout(t.id, { type: forceCycle ? "scrapeCycle" : "ensureLoop", reason });
      } catch (firstErr) {
        try {
          const platform = platformForTabUrl(t.url);
          const receiverMissing = isNoReceiverError(firstErr);
          const messageTimedOut = isTabMessageTimeout(firstErr);
          const cycleError = firstErr && firstErr.message ? firstErr.message : String(firstErr);
          if (platform && messageTimedOut) {
            const base = await ingestBase();
            const refreshed = await refreshContentScriptAndNudge(base, t, platform, "ensure_loop_message_timeout", {
              cycle_error: cycleError,
              message_timeout: true,
              recovery: "message_timeout_manifest_refresh"
            });
            await recordServiceWorkerRecovery(base, t, platform, "content_script_message_timeout", reason || "ensure_loop", {
              cycle_error: cycleError,
              message_timeout: true,
              refresh_attempted: true,
              refresh_ok: refreshed || null
            });
            await log("warn", `${platform.label}: scraper tab did not answer loop nudge within timeout; ${refreshed ? "hard-refreshed tab for manifest content script" : "leaving it open to finish current work"} (${reason})`);
          } else if (platform && receiverMissing) {
            const base = await ingestBase();
            await recordServiceWorkerRecovery(base, t, platform, "content_script_missing_refresh", reason || "ensure_loop", {
              cycle_error: cycleError,
              no_receiver: true
            });
            const reloaded = await refreshTabForMissingContentScript(base, t, platform, "ensure_loop_receiver_missing", {
              cycle_error: cycleError,
              no_receiver: true
            });
            if (reloaded) {
              await log("warn", `content scraper missing in tab ${t.id}; hard-refreshed so manifest content.js can reload (${reason})`);
            } else {
              await log("warn", `content scraper missing in tab ${t.id}; hard-refresh already debounced (${reason})`);
            }
          } else {
            throw firstErr;
          }
        } catch (e) {
          await log("warn", `content scraper recovery failed for tab ${t.id}: ${e && e.message ? e.message : e}`);
        }
      }
    }
    return true;
  }
  var lastKick = {};
  async function kick(reason, tabId) {
    if (tabId != null) {
      const now = Date.now();
      if (lastKick[tabId] && now - lastKick[tabId] < KICK_DEBOUNCE_MS) return;
      lastKick[tabId] = now;
    }
    return ensureLoops(reason);
  }
  async function tabForPlatform(p) {
    const tabs = await chrome.tabs.query({ url: platformUrlPatterns(p) });
    const selection = selectCanonicalScraperTabRows(tabs);
    await closeDuplicateScraperTabRows(selection.duplicateRows, `tabForPlatform:${p.id}`);
    const row = selection.rows.find((candidate) => candidate.platform.id === p.id);
    return row ? row.tab : null;
  }
  async function isLoggedIn(p) {
    if (!p.cookie) return null;
    try {
      const urls = [p.cookieUrl, ...p.cookieUrls || []].filter(Boolean);
      for (const url of urls) {
        const c = await chrome.cookies.get({ url, name: p.cookie });
        if (c && c.value) return true;
      }
      return false;
    } catch (e) {
      return null;
    }
  }
  async function platformStatuses() {
    const out = [];
    for (const p of globalThis.UC_PLATFORMS || []) {
      const tab = await tabForPlatform(p);
      out.push({ id: p.id, label: p.label, url: p.url, host: p.host, scraper: !!p.scraper, noLogin: !!p.noLogin, tabOpen: !!tab, tabId: tab ? tab.id : null, loggedIn: await isLoggedIn(p) });
    }
    return out;
  }

  // src/background/browser_upload.ts
  var BROWSER_UPLOAD_MAX_BYTES = 256 * 1024 * 1024;
  var BROWSER_UPLOAD_IMAGE_MIN_BYTES = 2e4;
  var BROWSER_UPLOAD_FETCH_TIMEOUT_MS = 45e3;
  var BROWSER_UPLOAD_POST_TIMEOUT_MS = 65e3;
  var BROWSER_UPLOAD_ATTEMPT_LIMIT_BY_PLATFORM = {
    instagram: 4,
    threads: 3,
    tiktok: 2,
    facebook: 6,
    x: 1,
    lemon8: 1
  };
  var browserUploadChains = {};
  function browserUploadAllowed(platform, rawUrl) {
    let host = "";
    try {
      host = new URL(rawUrl || "").hostname.toLowerCase();
    } catch (e) {
      return false;
    }
    if (platform === "tiktok") return tiktokBrowserUploadHostAllowed(host);
    const rules = {
      facebook: /(^|\.)(fbcdn\.net)$/i,
      threads: /(^|\.)((fbcdn\.net)|(cdninstagram\.com))$/i,
      instagram: /(^|\.)((fbcdn\.net)|(cdninstagram\.com))$/i,
      x: /(^|\.)((twimg\.com)|(twitter\.com)|(x\.com))$/i,
      lemon8: /(^|\.)((lemon8-app\.com)|(byteimg\.com)|(ibytedtos\.com))$/i
    };
    return Boolean((rules[platform] || /$a/).test(host));
  }
  function tiktokBrowserUploadHostAllowed(host) {
    const h = String(host || "").toLowerCase();
    if (/(^|\.)((tiktokcdn|tiktokv|byteoversea|byteimg|ibytedtos|muscdn)\.com)$/i.test(h)) return true;
    if (h === "sf16-website-login.neutral.ttwstatic.com") return true;
    return /^v\d+-webapp(?:-[a-z0-9-]+)?\.tiktok\.com$/i.test(h);
  }
  function shouldBrowserUploadMedia(item) {
    if (!item || !item.url) return false;
    if (item.browser_upload === true || item.browser_upload_only === true) return true;
    return String(item.content_type || "").toLowerCase() === "video";
  }
  function arrayBufferToBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let out = "";
    const chunk = 32768;
    for (let i = 0; i < bytes.length; i += chunk) {
      out += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(out);
  }
  function platformUploadKey(platform) {
    return String(platform || "unknown").toLowerCase() || "unknown";
  }
  function browserUploadAttemptLimit(platform) {
    const n = Number(BROWSER_UPLOAD_ATTEMPT_LIMIT_BY_PLATFORM[platformUploadKey(platform)]);
    return Number.isFinite(n) && n > 0 ? n : 2;
  }
  async function fetchWithAbort(url, options, timeoutMs) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      return await fetch(url, { ...options || {}, signal: ctrl.signal });
    } finally {
      clearTimeout(timer);
    }
  }
  async function uploadMediaViaBrowser(base, msg, item, senderTabId = null) {
    const key = platformUploadKey(msg.platform || "instagram");
    const prev = browserUploadChains[key] || Promise.resolve();
    const next = prev.catch(() => null).then(() => uploadMediaViaBrowserNow(base, msg, item, senderTabId));
    browserUploadChains[key] = next.catch(() => null);
    return next;
  }
  function safeUploadFilename(item, blob) {
    const rawKind = String(item && item.content_type ? item.content_type : "media").toLowerCase();
    const rawId = String(item && item.content_id ? item.content_id : "browser_upload");
    const kind = rawKind.replace(/[^a-z0-9_.-]+/g, "_").slice(0, 24) || "media";
    const id = rawId.replace(/[^a-zA-Z0-9_.-]+/g, "_").slice(0, 96) || "browser_upload";
    const mime = String(blob && blob.type ? blob.type : "").toLowerCase();
    const ext = mime.includes("png") ? ".png" : mime.includes("webp") ? ".webp" : mime.includes("gif") ? ".gif" : mime.includes("mp4") ? ".mp4" : mime.includes("jpeg") || mime.includes("jpg") ? ".jpg" : "";
    return `${kind}_${id}${ext}`;
  }
  async function postBrowserUpload(base, payload, blob) {
    const form = new FormData();
    form.append("metadata", JSON.stringify(payload));
    form.append("file", blob, safeUploadFilename(payload.item || {}, blob));
    let r = await fetchWithAbort(base + "/social/ingest-upload-binary", {
      method: "POST",
      headers: { ...await bridgeHeaders() },
      body: form
    }, BROWSER_UPLOAD_POST_TIMEOUT_MS);
    if (r.status !== 404 && r.status !== 405) return r;
    const b64 = arrayBufferToBase64(await blob.arrayBuffer());
    return fetchWithAbort(base + "/social/ingest-upload", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
      body: JSON.stringify({
        ...payload,
        item: {
          ...payload.item || {},
          data_b64: b64
        }
      })
    }, BROWSER_UPLOAD_POST_TIMEOUT_MS);
  }
  async function fetchBlobViaMainWorld(tabId, url) {
    if (!Number.isInteger(tabId) || tabId < 0 || !/^https:\/\//i.test(url || "")) {
      return { ok: false, reason: "main_world_unavailable" };
    }
    let res = null;
    let timer = null;
    try {
      res = await Promise.race([
        chrome.tabs.sendMessage(tabId, {
          type: "fetchBlobInMainWorld",
          url,
          maxBytes: BROWSER_UPLOAD_MAX_BYTES
        }),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("main_world_blob_timeout")), BROWSER_UPLOAD_FETCH_TIMEOUT_MS + 5e3);
        })
      ]);
    } catch (e) {
      return { ok: false, reason: String(e && e.message || e || "main_world_send_failed") };
    } finally {
      if (timer) clearTimeout(timer);
    }
    if (!res || !res.ok || !res.blobUrl || !/^blob:https:\/\//i.test(res.blobUrl)) {
      return { ok: false, reason: res && res.reason || "main_world_blob_failed" };
    }
    try {
      const blobResp = await fetchWithAbort(res.blobUrl, {}, BROWSER_UPLOAD_FETCH_TIMEOUT_MS);
      if (!blobResp.ok) return { ok: false, reason: "blob_http_" + blobResp.status };
      const blob = await blobResp.blob();
      if (!blob || !blob.size) return { ok: false, reason: "empty_blob" };
      if (blob.size > BROWSER_UPLOAD_MAX_BYTES) return { ok: false, reason: "too_large", bytes: blob.size };
      return {
        ok: true,
        blob,
        mimeType: blob.type || res.mimeType || null,
        transport: "main_world_blob_multipart"
      };
    } catch (e) {
      return { ok: false, reason: e && e.name === "AbortError" ? "blob_timeout" : String(e && e.message || e) };
    } finally {
      chrome.tabs.sendMessage(tabId, {
        type: "revokeBlobInMainWorld",
        blobUrl: res.blobUrl
      }).catch(() => {
      });
    }
  }
  async function uploadMediaViaBrowserNow(base, msg, item, senderTabId = null) {
    const platform = msg.platform || "instagram";
    if (!browserUploadAllowed(platform, item.url)) return { ok: false, reason: "disallowed_host" };
    try {
      let blob = null;
      let mimeType = null;
      let transport = "multipart";
      let swFailureReason = null;
      if (platform === "tiktok" && Number.isInteger(senderTabId)) {
        const mw = await fetchBlobViaMainWorld(senderTabId, item.url);
        if (mw.ok) {
          blob = mw.blob;
          mimeType = mw.mimeType;
          transport = mw.transport;
        } else {
          swFailureReason = mw.reason;
        }
      }
      if (!blob) {
        try {
          const response = await fetchWithAbort(item.url, {
            credentials: "include",
            cache: "force-cache",
            // Ranged request, as a real <video> player sends. TikTok's CDN (Akamai)
            // answers a plain extension-origin GET for /video/tos/ with 403 "Access
            // Denied". Range flips that to 206 ONLY when the asset is already warm in
            // Chrome's HTTP cache because the page played it; a cold playAddr URL
            // still 403s from the worker, so TikTok uses fetchBlobViaMainWorld above.
            headers: { Range: "bytes=0-" }
          }, BROWSER_UPLOAD_FETCH_TIMEOUT_MS);
          if (!response.ok) {
            swFailureReason = "http_" + response.status;
          } else {
            const headerSize = Number(response.headers.get("content-length") || 0);
            if (headerSize && headerSize > BROWSER_UPLOAD_MAX_BYTES) return { ok: false, reason: "too_large_header", bytes: headerSize };
            const fetchedBlob = await response.blob();
            if (fetchedBlob.size > BROWSER_UPLOAD_MAX_BYTES) return { ok: false, reason: "too_large", bytes: fetchedBlob.size };
            blob = fetchedBlob;
            mimeType = fetchedBlob.type || response.headers.get("content-type") || null;
          }
        } catch (e) {
          swFailureReason = e && e.name === "AbortError" ? "timeout" : String(e.message || e);
        }
      }
      if (!blob && platform !== "tiktok" && Number.isInteger(senderTabId) && (swFailureReason === "http_403" || swFailureReason === "http_401" || /failed to fetch/i.test(swFailureReason || ""))) {
        const mw = await fetchBlobViaMainWorld(senderTabId, item.url);
        if (mw.ok) {
          blob = mw.blob;
          mimeType = mw.mimeType;
          transport = mw.transport;
        }
      }
      if (!blob) return { ok: false, reason: swFailureReason || "fetch_failed" };
      const isImage = String(item.content_type || "").toLowerCase() === "photo" || /^image\//i.test(String(mimeType || ""));
      if (isImage && blob.size < BROWSER_UPLOAD_IMAGE_MIN_BYTES) {
        return { ok: false, skipped_below_min: true, reason: "below_image_min", bytes: blob.size };
      }
      const payload = withExtensionVersion({
        platform,
        username: msg.username,
        collection_surface: msg.collection_surface || "unknown",
        item: {
          ...item,
          collection_surface: item.collection_surface || msg.collection_surface || "unknown",
          mime_type: mimeType,
          meta: { ...item.meta || {}, browser_upload: true, browser_upload_transport: transport }
        },
        file_size: blob.size,
        mime_type: mimeType
      });
      const r = await postBrowserUpload(base, payload, blob);
      const j = await r.json().catch(() => ({}));
      const accepted = Number(j.accepted ?? j.stored ?? 0);
      const saved = Number(j.saved ?? (j.deduped ? 0 : j.stored || 0));
      const deduped = j.deduped === true ? 1 : 0;
      const rejectStats = j.reject_stats || null;
      const reason = j.reason || topRejectReason(rejectStats) || (r.ok ? "not_accepted" : "http_" + r.status);
      return {
        ok: r.ok && accepted > 0,
        accepted,
        stored: accepted,
        saved,
        deduped,
        reason,
        reject_stats: rejectStats
      };
    } catch (e) {
      return { ok: false, reason: e && e.name === "AbortError" ? "timeout" : String(e.message || e) };
    }
  }
  function topRejectReason(stats) {
    if (!stats || typeof stats !== "object") return "";
    let best = "";
    let bestCount = -1;
    for (const [key, raw] of Object.entries(stats)) {
      const count = Number(raw || 0);
      if (count > bestCount) {
        best = key;
        bestCount = count;
      }
    }
    return best;
  }
  function prioritizeBrowserUploadCandidates(items) {
    const score = (item) => {
      const meta = item && typeof item === "object" && item.meta && typeof item.meta === "object" ? item.meta : {};
      let s = 0;
      if (meta.revisit_content_id && item.content_id && String(item.content_id) === String(meta.revisit_content_id)) s += 4;
      if (String(item && item.content_type || "").toLowerCase() === "video" || item && item.browser_upload_only === true) s += 2;
      return s;
    };
    return (items || []).filter(shouldBrowserUploadMedia).slice().sort((a, b) => score(b) - score(a));
  }
  async function uploadBrowserMediaCandidates(base, msg, items, senderTabId = null) {
    const candidates = prioritizeBrowserUploadCandidates(items);
    const limit = browserUploadAttemptLimit(msg.platform || "instagram");
    const scanWindow = candidates.slice(0, limit * 3);
    const deferredCandidates = candidates.slice(limit * 3);
    let accepted = 0;
    let saved = 0;
    let deduped = 0;
    let attempted = 0;
    let skipped = 0;
    const failures = {};
    const failedCandidates = [];
    for (const item of scanWindow) {
      if (attempted >= limit) {
        deferredCandidates.push(item);
        continue;
      }
      const result = await uploadMediaViaBrowser(base, msg, item, senderTabId);
      if (result && result.skipped_below_min) {
        skipped++;
        continue;
      }
      attempted++;
      if (result.ok) {
        accepted += Number(result.accepted || 1);
        saved += Number(result.saved || 0);
        deduped += Number(result.deduped || 0);
      } else {
        failures[result.reason || "failed"] = (failures[result.reason || "failed"] || 0) + 1;
        failedCandidates.push({ item, result, ingest_mode: "browser_upload" });
      }
    }
    for (const item of deferredCandidates) {
      const result = {
        ok: false,
        reason: "deferred_upload_budget",
        upload_attempt_limit: limit
      };
      failures.deferred_upload_budget = (failures.deferred_upload_budget || 0) + 1;
      failedCandidates.push({ item, result, ingest_mode: "browser_upload" });
    }
    if (attempted || deferredCandidates.length) {
      const detail = ` (${saved} new${deduped ? `, ${deduped} duplicate` : ""})`;
      await log(
        accepted ? Object.keys(failures).length ? "warn" : "info" : "warn",
        `\u{1F4E6} ${msg.platform || "instagram"} \xB7 ${msg.username} \xB7 browser-upload ${accepted}/${attempted} accepted${detail}${deferredCandidates.length ? `, ${deferredCandidates.length} deferred` : ""}`
      );
      if (Object.keys(failures).length) await log("warn", `browser-upload misses: ${JSON.stringify(failures)}`);
    }
    if (failedCandidates.length) await recordBrowserMediaCandidateResults(base, msg, failedCandidates);
    return { attempted, skipped, deferred: deferredCandidates.length, stored: accepted, accepted, saved, deduped, failures };
  }
  function hasActiveBrowserMediaRevisit(items) {
    return (items || []).some((it) => {
      const meta = it && typeof it === "object" && it.meta && typeof it.meta === "object" ? it.meta : {};
      return !!(meta.revisit_content_id || meta.revisit_platform);
    });
  }
  async function recordBrowserMediaCandidateResults(base, msg, items) {
    try {
      const r = await fetch(base + "/social/browser-media-candidates", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
        body: JSON.stringify(withExtensionVersion({
          platform: msg.platform || "instagram",
          username: msg.username || "unknown",
          items
        }))
      });
      if (!r.ok) await log("warn", `browser media candidate ledger failed: HTTP ${r.status}`);
    } catch (e) {
      await log("warn", `browser media candidate ledger failed: ${e.message || e}`);
    }
  }
  async function openOrFocus(p, { active = false } = {}) {
    try {
      const tab = await tabForPlatform(p);
      if (tab) {
        await chrome.tabs.update(tab.id, { active });
        return { id: p.id, focused: true, tabId: tab.id };
      }
      const created = await createTabInSocialGroup({ url: p.url, active });
      await log("info", `opened tab: ${p.label}`);
      return { id: p.id, opened: true, tabId: created.id };
    } catch (e) {
      await log("error", `open ${p.label} failed: ${e.message}`);
      return { id: p.id, error: String(e.message || e) };
    }
  }

  // src/background/memory.ts
  var MEMORY_SENSITIVE_PLATFORMS = /* @__PURE__ */ new Set(["facebook", "threads"]);
  var MEMORY_RELOAD_THRESHOLD_JS_MB = 250;
  var MEMORY_RELOAD_DOM_NODES = 4e4;
  var MEMORY_RELOAD_MIN_INTERVAL_MIN = 90;
  var MEMORY_TIME_CAP_MIN = 240;
  var MEMORY_LAST_RELOAD_KEY = "ucMemoryLastReloadByTab";
  var MEMORY_THRESHOLD_MB_OVERRIDE_KEY = "memoryReloadThresholdMB";
  var MEMORY_DOM_OVERRIDE_KEY = "memoryReloadDomNodes";
  async function fetchTabMemoryMetrics(tabId) {
    const reader = () => ({
      js_heap_bytes: typeof performance !== "undefined" && performance.memory && performance.memory.usedJSHeapSize || null,
      js_heap_limit_bytes: typeof performance !== "undefined" && performance.memory && performance.memory.jsHeapSizeLimit || null,
      dom_nodes: document.querySelectorAll("*").length
    });
    let isolatedResult = null;
    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId },
        func: reader
      });
      if (results && results[0] && results[0].result) isolatedResult = results[0].result;
    } catch (e) {
      return { error: e && e.message || String(e) };
    }
    if (isolatedResult && isolatedResult.js_heap_bytes !== null) return isolatedResult;
    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId },
        world: "MAIN",
        func: reader
      });
      if (results && results[0] && results[0].result) {
        const main = results[0].result;
        return {
          js_heap_bytes: main.js_heap_bytes !== null ? main.js_heap_bytes : isolatedResult && isolatedResult.js_heap_bytes,
          js_heap_limit_bytes: main.js_heap_limit_bytes !== null ? main.js_heap_limit_bytes : isolatedResult && isolatedResult.js_heap_limit_bytes,
          dom_nodes: main.dom_nodes !== null ? main.dom_nodes : isolatedResult && isolatedResult.dom_nodes
        };
      }
    } catch (e) {
      if (isolatedResult) return isolatedResult;
      return { error: e && e.message || String(e) };
    }
    return isolatedResult;
  }
  async function memoryReloadThresholdMB() {
    try {
      const stored = await chrome.storage.local.get(MEMORY_THRESHOLD_MB_OVERRIDE_KEY);
      const value = Number(stored[MEMORY_THRESHOLD_MB_OVERRIDE_KEY]);
      if (Number.isFinite(value) && value > 0) return value;
    } catch (e) {
    }
    return MEMORY_RELOAD_THRESHOLD_JS_MB;
  }
  async function memoryReloadDomThreshold() {
    try {
      const stored = await chrome.storage.local.get(MEMORY_DOM_OVERRIDE_KEY);
      const value = Number(stored[MEMORY_DOM_OVERRIDE_KEY]);
      if (Number.isFinite(value) && value > 0) return value;
    } catch (e) {
    }
    return MEMORY_RELOAD_DOM_NODES;
  }
  async function checkMemorySensitiveTabs(reason = "scheduled") {
    if (_tabsOpInProgress) return { skipped: true, reason: "tabs_operation_in_progress", checked: 0, reloaded: 0 };
    const base = await ingestBase();
    const now = Date.now();
    const jsThresholdMB = await memoryReloadThresholdMB();
    const jsThresholdBytes = jsThresholdMB * 1024 * 1024;
    const domThreshold = await memoryReloadDomThreshold();
    const minIntervalMs = MEMORY_RELOAD_MIN_INTERVAL_MIN * 60 * 1e3;
    const timeCapMs = MEMORY_TIME_CAP_MIN * 60 * 1e3;
    const stored = await chrome.storage.local.get(MEMORY_LAST_RELOAD_KEY);
    const lastByTab = { ...stored[MEMORY_LAST_RELOAD_KEY] || {} };
    let allTabs = [];
    try {
      allTabs = await chrome.tabs.query({ url: scraperUrlPatterns() });
    } catch (e) {
      return { skipped: true, reason: "tabs_query_failed", error: e && e.message || String(e), checked: 0, reloaded: 0 };
    }
    const selection = selectCanonicalScraperTabRows(allTabs);
    const { activeIds } = await scraperTabSelection();
    const rows = selection.rows.filter((r) => r.platform && activeIds.has(r.platform.id) && MEMORY_SENSITIVE_PLATFORMS.has(r.platform.id));
    let checked = 0;
    let reloaded = 0;
    const reasons = [];
    for (const row of rows) {
      const tab = row.tab;
      const platform = row.platform;
      if (!tab || tab.id == null) continue;
      checked++;
      const key = `${platform.id}:${tab.id}`;
      const lastAtStored = Number(lastByTab[key] || 0);
      const inMemLastReload = Number(lastForcedReloadByTab[String(tab.id)] || 0);
      const lastAt = Math.max(lastAtStored, inMemLastReload);
      const ageMs = lastAt ? now - lastAt : Number.POSITIVE_INFINITY;
      const metrics = await fetchTabMemoryMetrics(tab.id);
      const jsHeapBytes = metrics && Number.isFinite(Number(metrics.js_heap_bytes)) ? Number(metrics.js_heap_bytes) : null;
      const jsHeapMB = jsHeapBytes !== null ? Number((jsHeapBytes / (1024 * 1024)).toFixed(1)) : null;
      const domNodes = metrics && Number.isFinite(Number(metrics.dom_nodes)) ? Number(metrics.dom_nodes) : null;
      const metricsError = metrics && metrics.error ? String(metrics.error) : null;
      const overHeap = jsHeapBytes !== null && jsHeapBytes >= jsThresholdBytes;
      const overNodes = domNodes !== null && domNodes >= domThreshold;
      const overTimeCap = lastAtStored > 0 && ageMs >= timeCapMs;
      let triggerReason = null;
      if (overHeap) triggerReason = "js_heap_over_threshold";
      else if (overNodes) triggerReason = "dom_nodes_over_threshold";
      else if (overTimeCap) triggerReason = "time_cap_exceeded";
      const baseExtras = {
        memory_js_heap_bytes: jsHeapBytes,
        memory_js_heap_mb: jsHeapMB,
        memory_dom_nodes: domNodes,
        memory_threshold_mb: jsThresholdMB,
        memory_dom_threshold: domThreshold,
        memory_last_reload_age_ms: Number.isFinite(ageMs) ? ageMs : null,
        memory_metrics_error: metricsError,
        memory_check_reason: reason
      };
      if (!triggerReason) {
        await recordServiceWorkerRecovery(base, tab, platform, "memory_check_skipped", "under_threshold", baseExtras);
        if (!lastAtStored) {
          lastByTab[key] = now;
        }
        continue;
      }
      if (ageMs < minIntervalMs) {
        await recordServiceWorkerRecovery(base, tab, platform, "memory_reload_debounced", triggerReason, baseExtras);
        continue;
      }
      reasons.push(`${platform.id}:${triggerReason}`);
      await recordServiceWorkerRecovery(base, tab, platform, "memory_soft_reload", triggerReason, baseExtras);
      try {
        await chrome.tabs.reload(tab.id, { bypassCache: false });
        reloaded++;
        lastByTab[key] = now;
        lastForcedReloadByTab[String(tab.id)] = now;
        await log(
          "warn",
          `${platform.label}: memory soft-reload (${triggerReason}; jsHeap=${jsHeapMB !== null ? jsHeapMB + "MB" : "?"} nodes=${domNodes !== null ? domNodes : "?"})`
        );
        schedulePostReloadScrapeNudge(base, tab, platform, `memory_soft_reload_${triggerReason}`, {
          memory_js_heap_mb: jsHeapMB,
          memory_dom_nodes: domNodes,
          memory_reload_reason: triggerReason
        });
      } catch (e) {
        await recordServiceWorkerRecovery(base, tab, platform, "memory_reload_failed", triggerReason, {
          ...baseExtras,
          reload_error: e && e.message || String(e)
        });
      }
    }
    await chrome.storage.local.set({ [MEMORY_LAST_RELOAD_KEY]: lastByTab });
    const prevStatus = await getStatus();
    const prevCount = Number(prevStatus.memoryReloadCount || 0);
    const patch = { lastMemoryCheckAt: now, lastMemoryCheckReason: reason };
    if (reloaded > 0) {
      patch.memoryReloadCount = prevCount + reloaded;
      patch.lastMemoryReloadAt = now;
      patch.lastMemoryReloadReasons = reasons;
    }
    await setStatus(patch);
    return { checked, reloaded, reasons };
  }

  // src/background/revisit_watchdog.ts
  var BROWSER_REVISIT_WATCHDOG_PREFIX = "uc-browser-revisit-watchdog:";
  var BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS = 12e4;
  var BROWSER_REVISIT_RESULT_TIMEOUT_MS = 10 * 60 * 1e3;
  function browserRevisitWatchdogKey(queue, platform) {
    return `ucBrowserRevisitWatchdog:${queue}:${platform}`;
  }
  function browserRevisitWatchdogAlarm(queue, platform) {
    return `${BROWSER_REVISIT_WATCHDOG_PREFIX}${queue}:${platform}`;
  }
  async function armBrowserRevisitWatchdog(msg, sender) {
    const queue = msg && msg.queue === "tiktok" ? "tiktok" : "browser";
    const platform = queue === "tiktok" ? "tiktok" : String(msg && msg.platform || "").toLowerCase();
    const contentId = String(msg && msg.content_id || "").trim();
    const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
    if (!platform || !contentId || tabId == null) return { ok: false };
    const key = browserRevisitWatchdogKey(queue, platform);
    const alarmName = browserRevisitWatchdogAlarm(queue, platform);
    const values = await chrome.storage.local.get(key);
    const existing = values && values[key];
    const claimAttempt = msg.claim_attempt == null ? null : Number(msg.claim_attempt);
    if (existing && existing.content_id === contentId && existing.claim_attempt === claimAttempt && existing.tab_id === tabId && existing.url === msg.url) {
      await chrome.alarms.create(alarmName, { when: existing.deadline_at || Date.now() + BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS });
      return { ok: true };
    }
    const startedAt = Number(msg.navigation_started_at || Date.now());
    const state = {
      queue,
      platform,
      content_id: contentId,
      claim_attempt: claimAttempt,
      tab_id: tabId,
      url: String(msg.url || ""),
      phase: "navigation",
      deadline_at: startedAt + BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS
    };
    await chrome.storage.local.set({ [key]: state });
    await chrome.alarms.create(alarmName, { when: state.deadline_at });
    return { ok: true };
  }
  function browserRevisitPageMatches(platform, actualUrl, targetUrl) {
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
    } catch (_) {
      return false;
    }
  }
  async function clearBrowserRevisitWatchdog(queue, platform, contentId, claimAttempt) {
    const key = browserRevisitWatchdogKey(queue, platform);
    const alarmName = browserRevisitWatchdogAlarm(queue, platform);
    const values = await chrome.storage.local.get(key);
    const existing = values && values[key];
    if (!existing || existing.content_id !== contentId || existing.claim_attempt !== claimAttempt) return;
    await chrome.storage.local.remove(key);
    await chrome.alarms.clear(alarmName);
  }
  async function runBrowserRevisitWatchdog(alarmName) {
    const suffix = alarmName.slice(BROWSER_REVISIT_WATCHDOG_PREFIX.length);
    const [queue, ...platformParts] = suffix.split(":");
    const platform = platformParts.join(":");
    if (!(/* @__PURE__ */ new Set(["browser", "tiktok"])).has(queue) || !platform) return;
    const key = browserRevisitWatchdogKey(queue, platform);
    const values = await chrome.storage.local.get(key);
    const state = values && values[key];
    if (!state || !state.content_id) return;
    if (Number(state.deadline_at || 0) > Date.now()) {
      await chrome.alarms.create(alarmName, { when: state.deadline_at });
      return;
    }
    let tab = null;
    try {
      tab = await chrome.tabs.get(state.tab_id);
    } catch (_) {
    }
    if (tab && browserRevisitPageMatches(platform, tab.url || "", state.url || "")) {
      if (state.phase === "navigation") {
        const next2 = { ...state, phase: "result", deadline_at: Date.now() + BROWSER_REVISIT_RESULT_TIMEOUT_MS };
        await chrome.storage.local.set({ [key]: next2 });
        await chrome.alarms.create(alarmName, { when: next2.deadline_at });
        return;
      }
    }
    const reason = !tab ? "detail_tab_closed" : state.phase === "navigation" ? "detail_navigation_timeout" : "detail_result_timeout";
    try {
      const base = await ingestBase();
      const endpoint = queue === "tiktok" ? "/social/tiktok-revisit-result" : "/social/browser-revisit-result";
      const body = {
        content_id: state.content_id,
        claim_attempt: state.claim_attempt,
        status: "failed",
        reason,
        username: null
      };
      if (queue === "browser") body.platform = platform;
      const result = await postJsonWithTimeout(
        base + endpoint,
        withExtensionVersion(body),
        SCRAPER_HEARTBEAT_TIMEOUT_MS
      );
      const responseBody = JSON.parse(result.body || "{}");
      if (result.response && result.response.ok && responseBody.accepted === false) {
        await clearBrowserRevisitWatchdog(queue, platform, state.content_id, state.claim_attempt);
        return;
      }
      if (result.response && result.response.ok && responseBody.accepted === true) {
        await clearBrowserRevisitWatchdog(queue, platform, state.content_id, state.claim_attempt);
        await log("warn", `${platform} browser revisit lease released after ${reason}`);
        return;
      }
    } catch (_) {
    }
    const next = { ...state, deadline_at: Date.now() + 2 * 60 * 1e3 };
    await chrome.storage.local.set({ [key]: next });
    await chrome.alarms.create(alarmName, { when: next.deadline_at });
  }

  // src/background/content_injection.ts
  var CONTENT_SCRIPT_FILE = "dist/content.js";
  var CONTENT_INJECT_DEBOUNCE_MS = 60 * 1e3;
  var _lastContentInjectByTab = {};
  function injectableScraperUrl(url) {
    const u = String(url || "");
    if (!/^https:\/\//i.test(u)) return false;
    if (/chrome-error:\/\/|chromewebdata/i.test(u)) return false;
    return true;
  }
  function _contentScriptLivenessProbe() {
    try {
      const state = globalThis.__UC_CONTENT_SCRIPT_ACTIVE__;
      return !!(state && typeof state === "object" && state.running === true);
    } catch (e) {
      return false;
    }
  }
  async function _contentScriptActiveInTab(tabId) {
    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId, allFrames: false },
        func: _contentScriptLivenessProbe
      });
      return !!(results && results[0] && results[0].result === true);
    } catch (e) {
      return null;
    }
  }
  async function _injectContentScript(tabId) {
    await chrome.scripting.executeScript({
      target: { tabId, allFrames: false },
      files: [CONTENT_SCRIPT_FILE]
      // DEFAULT world (isolated) — intentionally NOT { world: "MAIN" }.
    });
  }
  async function ensureContentScriptsInjected(reason) {
    if (!(chrome.scripting && chrome.scripting.executeScript)) return 0;
    let allTabs;
    try {
      allTabs = await chrome.tabs.query({ url: scraperUrlPatterns() });
    } catch (e) {
      await log("warn", `content-script safety net tab query failed (${reason}): ${e && e.message ? e.message : e}`);
      return 0;
    }
    const selection = selectCanonicalScraperTabRows(allTabs);
    let activeIds;
    try {
      ({ activeIds } = await scraperTabSelection());
    } catch (e) {
      activeIds = null;
    }
    const rows = selection.rows.filter((row) => !activeIds || activeIds.has(row.platform.id));
    let injected = 0;
    for (const row of rows) {
      const tab = row.tab;
      if (!tab || tab.id == null || !injectableScraperUrl(tab.url)) continue;
      const key = String(tab.id);
      const now = Date.now();
      const lastAt = Number(_lastContentInjectByTab[key] || 0);
      const active = await _contentScriptActiveInTab(tab.id);
      if (active === true || active === null) continue;
      if (lastAt && now - lastAt < CONTENT_INJECT_DEBOUNCE_MS) continue;
      _lastContentInjectByTab[key] = now;
      try {
        await _injectContentScript(tab.id);
        injected += 1;
        const platform = platformForTabUrl(tab.url);
        await log("warn", `content script missing in ${platform ? platform.label : "scraper"} tab ${tab.id}; re-injected dist/content.js (isolated world) without reload (${reason})`);
      } catch (e) {
        const error = String(e && e.message ? e.message : e);
        const browserErrorDocument = /chrome-error:\/\/|chromewebdata/i.test(error);
        await log(
          browserErrorDocument ? "info" : "warn",
          `${browserErrorDocument ? "content script re-inject skipped on browser error page" : "content script re-inject failed"} for tab ${tab.id}: ${error}`
        );
      }
    }
    return injected;
  }

  // src/shared/platforms.ts
  var UC_PLATFORMS = [
    { id: "instagram", label: "Instagram", url: "https://www.instagram.com/", host: "www.instagram.com", cookieUrl: "https://www.instagram.com", cookie: "sessionid", scraper: true },
    // Threads moved threads.net → threads.com in Apr 2025 (.net just redirects).
    { id: "threads", label: "Threads", url: "https://www.threads.com/", host: "www.threads.com", cookieUrl: "https://www.threads.com", cookie: "sessionid", scraper: true },
    // Keep one visible /following tab per platform; broader coverage runs in that tab.
    { id: "tiktok", label: "TikTok", url: "https://www.tiktok.com/following", host: "www.tiktok.com", cookieUrl: "https://www.tiktok.com", cookie: "sessionid", scraper: true },
    // Keep the single visible tab on the populated For You feed; the extension
    // supplements the headless API collector with paced DOM media candidates.
    { id: "lemon8", label: "Lemon8", url: "https://www.lemon8-app.com/feed/foryou", host: "www.lemon8-app.com", cookieUrl: "https://www.lemon8-app.com", cookie: "sessionid", scraper: true, noLogin: true },
    { id: "x", label: "Twitter / X", url: "https://x.com/home", host: "x.com", aliasHosts: ["twitter.com"], cookieUrl: "https://x.com", cookie: "auth_token", scraper: true },
    { id: "facebook", label: "Facebook", url: "https://www.facebook.com/", host: "www.facebook.com", cookieUrl: "https://www.facebook.com", cookie: "c_user", scraper: true },
    { id: "strava", label: "Strava", url: "https://www.strava.com/dashboard", host: "www.strava.com", cookieUrl: "https://www.strava.com", cookie: "_strava4_session", scraper: true },
    { id: "pinterest", label: "Pinterest", url: "https://www.pinterest.com/", host: "pinterest.com", cookieUrl: "https://www.pinterest.com", cookie: "_pinterest_sess", scraper: true },
    { id: "snapchat", label: "Snapchat", url: "https://www.snapchat.com/", host: "snapchat.com", cookieUrl: "https://accounts.snapchat.com", cookie: "__Host-sc-a-auth-session", scraper: true },
    { id: "airbnb", label: "Airbnb", url: "https://www.airbnb.com/", host: "airbnb.com", aliasHosts: ["airbnb.com.sg", "airbnb.co.uk", "airbnb.co.kr"], cookieUrl: "https://www.airbnb.com", cookieUrls: ["https://www.airbnb.com.sg", "https://www.airbnb.co.uk", "https://www.airbnb.co.kr"], cookie: "_aat", scraper: true },
    // Managed for authenticated CDP cookie snapshots; collection remains source-owned.
    { id: "bluesky", label: "Bluesky", url: "https://bsky.app/", host: "bsky.app", cookieUrl: "https://bsky.app", cookie: "sid", scraper: true },
    { id: "youtube", label: "YouTube", url: "https://www.youtube.com/", host: "www.youtube.com", cookieUrl: "https://www.youtube.com", cookie: "SID", scraper: true }
  ];

  // src/background/startup.ts
  var ALARM = "uc-scrape";
  var WATCHDOG_MIN = 7;
  var ALARM_REFRESH = "uc-refresh";
  var REFRESH_MIN = 45;
  var ALARM_MEMORY = "uc-memory-check";
  var MEMORY_CHECK_INTERVAL_MIN = 30;
  var _startupRecoveryChain = Promise.resolve();
  async function scheduleAlarm() {
    chrome.alarms.create(ALARM, { periodInMinutes: WATCHDOG_MIN });
    chrome.alarms.create(ALARM_REFRESH, { periodInMinutes: REFRESH_MIN });
    chrome.alarms.create(ALARM_MEMORY, { periodInMinutes: MEMORY_CHECK_INTERVAL_MIN });
    await setStatus({ swStartedAt: Date.now() });
    const ver = chrome.runtime.getManifest && chrome.runtime.getManifest().version || "?";
    await log("info", `worker started v${ver} - jittered tabs + ${WATCHDOG_MIN}-min watchdog + ${REFRESH_MIN}-min refresh + ${MEMORY_CHECK_INTERVAL_MIN}-min memory check`);
    await reportBridgeHeartbeat("schedule_alarm");
    await reportScraperTabHeartbeats("schedule_alarm");
  }
  function runStartupRecovery(reason, options = {}) {
    const attempt = Number(options.attempt || 0);
    _startupRecoveryChain = _startupRecoveryChain.catch(() => null).then(() => performStartupRecovery(reason, { ...options, attempt })).catch((e) => log("warn", `${reason} recovery failed: ${e && e.message ? e.message : e}`));
    return _startupRecoveryChain;
  }
  async function performStartupRecovery(reason, options = {}) {
    const attempt = Number(options.attempt || 0);
    const retries = Math.max(0, Number(options.retries || 0));
    const force = !!options.force;
    const refreshTabs = !!options.refreshTabs;
    const openTabs = options.openTabs !== false;
    const refreshForce = options.refreshForce !== false;
    await setStatus({
      swStartedAt: Date.now(),
      lastStartupRecoveryAt: Date.now(),
      lastStartupRecoveryReason: reason,
      lastStartupRecoveryAttempt: attempt
    });
    await log("info", `startup recovery ${reason}${attempt ? " retry " + attempt : ""}`);
    if (attempt === 0 && shouldResetPageRecoveryForStartup(reason)) {
      await clearPageRecoveryState(reason).catch(() => {
      });
    }
    await scheduleAlarm().catch((e) => log("warn", `${reason} schedule failed: ${e && e.message ? e.message : e}`));
    if (openTabs) {
      await ensureScraperTabsOpen(reason, { force }).catch((e) => log("warn", `${reason} tab audit failed: ${e && e.message ? e.message : e}`));
    }
    await reportBridgeHeartbeat(reason).catch((e) => log("warn", `${reason} bridge heartbeat failed: ${e && e.message ? e.message : e}`));
    await reportScraperTabHeartbeats(reason).catch((e) => log("warn", `${reason} scraper heartbeat failed: ${e && e.message ? e.message : e}`));
    if (refreshTabs) {
      const refreshGapMs = Number.isFinite(Number(options.refreshGapMs)) ? Number(options.refreshGapMs) : 1500;
      await refreshScraperTabs({ bypassCache: true, force: refreshForce || force, reason, gapMs: refreshGapMs }).catch((e) => log("warn", `${reason} tab refresh failed: ${e && e.message ? e.message : e}`));
      await reportScraperTabHeartbeats(reason + "_refresh").catch((e) => log("warn", `${reason} refresh heartbeat failed: ${e && e.message ? e.message : e}`));
    }
    await ensureLoops(reason).catch((e) => log("warn", `${reason} loop nudge failed: ${e && e.message ? e.message : e}`));
    if (attempt < retries) {
      const delay = [45e3, 15e4, 36e4][Math.min(attempt, 2)];
      setTimeout(() => {
        runStartupRecovery(reason, { ...options, attempt: attempt + 1, retries });
      }, delay);
    }
  }

  // src/background.ts
  self.addEventListener("error", (event) => {
    const detail = {
      kind: "sw_error_event",
      message: event && event.message || null,
      filename: event && event.filename || null,
      lineno: event && event.lineno || null,
      colno: event && event.colno || null,
      stack: event && event.error && event.error.stack || null
    };
    try {
      console.error("[UC sw_error]", detail);
    } catch (_) {
    }
    try {
      _reportSwCrash(detail);
    } catch (_) {
    }
  });
  self.addEventListener("unhandledrejection", (event) => {
    const reason = event && event.reason;
    const detail = {
      kind: "sw_unhandled_rejection",
      message: reason && reason.message || (typeof reason === "string" ? reason : null),
      stack: reason && reason.stack || null
    };
    try {
      console.error("[UC sw_reject]", detail);
    } catch (_) {
    }
    try {
      _reportSwCrash(detail);
    } catch (_) {
    }
  });
  async function _reportSwCrash(detail) {
    try {
      chrome.storage.local.get("ucLog").then(({ ucLog = [] }) => {
        ucLog.push({ t: Date.now(), level: "error", msg: "sw_crash", detail });
        while (ucLog.length > 200) ucLog.shift();
        chrome.storage.local.set({ ucLog }).catch(() => {
        });
      }).catch(() => {
      });
    } catch (_) {
    }
    try {
      fetch("http://127.0.0.1:8765/social/sw-crash", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
        body: JSON.stringify({
          ...detail,
          extension_version: chrome.runtime.getManifest && chrome.runtime.getManifest().version || null,
          reported_at: Date.now()
        }),
        keepalive: true
      }).catch(() => {
      });
    } catch (_) {
    }
  }
  globalThis.UC_PLATFORMS = UC_PLATFORMS;
  var RELOAD_INTENT_KEY = "ucReloadIntent";
  var LOADED_VERSION_KEY = "ucLoadedExtensionVersion";
  async function fetchJsonWithTimeout(url, timeoutMs = 12e3, headers = {}) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const r = await fetch(url, { signal: ctrl.signal, headers });
      const j = await r.json().catch(() => ({}));
      return { response: r, json: j };
    } finally {
      clearTimeout(timer);
    }
  }
  chrome.runtime.onInstalled.addListener(async () => {
    runStartupRecovery("installed", { force: true, refreshTabs: true, refreshGapMs: 1500, retries: 2 });
  });
  chrome.runtime.onStartup.addListener(() => {
    runStartupRecovery("startup", { force: false, refreshTabs: true, refreshGapMs: 1500, retries: 2 });
  });
  chrome.alarms.onAlarm.addListener(async (a) => {
    if (a.name && a.name.startsWith(BROWSER_REVISIT_WATCHDOG_PREFIX)) {
      await runBrowserRevisitWatchdog(a.name);
    } else if (a.name && a.name.startsWith(PAGE_RECOVERY_PREFIX)) {
      await runPageRecovery(a.name.slice(PAGE_RECOVERY_PREFIX.length));
    } else if (a.name === EXTENSION_AUTO_RELOAD_ALARM) {
      try {
        chrome.runtime.reload();
      } catch (e) {
      }
    } else if (a.name === ALARM) {
      await _alarmJitter();
      await ensureScraperTabsOpen("watchdog");
      await reportScraperTabHeartbeats("watchdog");
      await ensureContentScriptsInjected("watchdog").catch(() => 0);
      await ensureLoops("watchdog");
    } else if (a.name === ALARM_REFRESH) {
      await _alarmJitter();
      await refreshScraperTabs({ reason: "scheduled" });
      await reportScraperTabHeartbeats("refresh");
    } else if (a.name === ALARM_MEMORY) {
      await _alarmJitter();
      await checkMemorySensitiveTabs("scheduled");
    }
  });
  chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
    if (info.status !== "complete" || !tab.url) return;
    const host = (() => {
      try {
        return new URL(tab.url).host;
      } catch (e) {
        return "";
      }
    })();
    if (scraperPlatforms().some((p) => platformHosts(p).includes(host))) kick("tab-loaded", tabId);
  });
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (msg && msg.type === "getBrowserTabId") {
      const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
      sendResponse({ ok: true, tab_id: tabId });
      return false;
    }
    if (msg && msg.type === "getBrowserRevisitTabState") {
      const tabId = Number(msg.tab_id);
      if (!Number.isInteger(tabId) || tabId < 0) {
        sendResponse({ ok: true, exists: false, at_target: false });
        return false;
      }
      chrome.tabs.get(tabId, (tab) => {
        const missing = Boolean(chrome.runtime.lastError) || !tab;
        sendResponse({
          ok: true,
          exists: !missing,
          at_target: !missing && browserRevisitPageMatches(
            String(msg.platform || "").toLowerCase(),
            tab.url || tab.pendingUrl || "",
            String(msg.url || "")
          )
        });
      });
      return true;
    }
    const fastReplyTypes = /* @__PURE__ */ new Set(["log", "tabReady", "loopStatus", "cycleReport"]);
    if (msg && fastReplyTypes.has(msg.type)) {
      sendResponse({ ok: true });
      (async () => {
        try {
          const base = await ingestBase();
          if (msg.type === "log") {
            await log(msg.level || "info", `[${msg.platform || "?"}] ${msg.msg}`);
            return;
          }
          if (msg.type === "tabReady") {
            return;
          }
          if (msg.type === "loopStatus") {
            await setStatus({
              loopRunning: !!msg.running,
              loopPlatform: msg.platform,
              loopPlatformLabel: msg.label || msg.platform,
              lastLoopPing: Date.now()
            });
            try {
              const tab = sender && sender.tab ? sender.tab : null;
              const platform = (globalThis.UC_PLATFORMS || []).find((p) => p.id === msg.platform) || {
                id: msg.platform,
                label: msg.label || msg.platform
              };
              const result = await postJsonWithTimeout(base + "/social/browser-heartbeat", withExtensionVersion({
                platform: msg.platform,
                label: msg.label || null,
                running: !!msg.running,
                url: msg.url || tab && tab.url || null,
                tab_id: tab ? tab.id : null,
                health_status: msg.health_status || null,
                health_reason: msg.health_reason || null,
                message_type: msg.type || null,
                loop_running: !!msg.running,
                content_age_seconds: msg.content_age_seconds ?? null,
                stale_after_ms: msg.stale_after_ms ?? null
              }), SCRAPER_HEARTBEAT_TIMEOUT_MS);
              await maybeForceScrapeCycle(tab, platform, result && result.body, "loop_status", base);
            } catch (e) {
            }
            return;
          }
          if (msg.type === "cycleReport") {
            await setStatus({ lastCycleAt: Date.now(), lastCycle: { platform: msg.platform, targets: msg.targets, saved: msg.saved, discovered: msg.discovered } });
            await clearPageRecoveryForTab(sender && sender.tab ? sender.tab.id : null, "cycle-ok");
            await log("info", `\u2705 cycle done [${msg.platform}]: ${msg.targets} targets, ${msg.saved} media candidate(s), ${msg.discovered} discovered`);
            return;
          }
        } catch (e) {
          try {
            await log("error", `fast-path ${msg.type} failed: ${e && e.message ? e.message : e}`);
          } catch (_) {
          }
        }
      })();
      return false;
    }
    (async () => {
      try {
        const base = await ingestBase();
        switch (msg.type) {
          case "browserPacing": {
            try {
              sendResponse(await browserPacing(msg.platform, msg.account));
            } catch (e) {
              sendResponse({ mode: "near_live_polling", volume_profile: "normal", fail_open: true });
            }
            break;
          }
          case "recoveryCleanPass": {
            try {
              const response = await fetch(base + "/social/recovery-clean-pass", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify({ source: msg.platform, account: msg.account || null })
              });
              sendResponse(await response.json().catch(() => ({ ok: false })));
            } catch (e) {
              sendResponse({ ok: false, error: String(e && e.message || e) });
            }
            break;
          }
          case "igCooldown": {
            try {
              const account = String(msg.account || msg.owner || "").trim();
              const qs = account ? `?account=${encodeURIComponent(account)}` : "";
              const r = await fetch(base + "/social/ig_cooldown" + qs, { headers: await bridgeHeaders() });
              sendResponse(await r.json());
            } catch (e) {
              sendResponse({ cooling: false, secs_left: 0, streak: 0 });
            }
            break;
          }
          case "getTargets": {
            try {
              const r = await fetch(base + `/social/targets?platform=${encodeURIComponent(msg.platform || "instagram")}`, { headers: await bridgeHeaders() });
              const j = await r.json();
              await setStatus({ ingestOk: true, lastIngestCheck: Date.now() });
              sendResponse(j.targets || []);
            } catch (e) {
              await setStatus({ ingestOk: false, lastIngestCheck: Date.now() });
              await log("error", `getTargets failed: ${e.message} (is ig_ingest up on ${base}?)`);
              sendResponse([]);
            }
            break;
          }
          case "getXProfileTarget": {
            try {
              const owner = String(msg.owner || "").trim();
              const qs = owner ? `?owner=${encodeURIComponent(owner)}` : "";
              const r = await fetch(base + "/social/x-profile-target" + qs, { headers: await bridgeHeaders() });
              const j = await r.json().catch(() => ({}));
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, target: null, error: String(e.message || e) });
            }
            break;
          }
          case "xProfileTargetResult": {
            try {
              const r = await fetch(base + "/social/x-profile-target-result", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  username: msg.username,
                  status: msg.status || "success",
                  reason: msg.reason || null,
                  owner: msg.owner || null
                }))
              });
              const j = await r.json().catch(() => ({}));
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "getTikTokRevisitTarget": {
            try {
              const owner = String(msg.owner || "").trim();
              const qs = owner ? `?owner=${encodeURIComponent(owner)}` : "";
              const r = await fetch(base + "/social/tiktok-revisit-target" + qs, { headers: await bridgeHeaders() });
              const j = await r.json().catch(() => ({}));
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, target: null, error: String(e.message || e) });
            }
            break;
          }
          case "browserRevisitNavigationStarted": {
            sendResponse(await armBrowserRevisitWatchdog(msg, sender));
            break;
          }
          case "getBrowserMediaRevisitTarget": {
            try {
              const platform = String(msg.platform || "").trim();
              const owner = String(msg.owner || "").trim();
              const params = new URLSearchParams();
              if (platform) params.set("platform", platform);
              if (owner) params.set("owner", owner);
              const qs = params.toString() ? "?" + params.toString() : "";
              const r = await fetch(base + "/social/browser-revisit-target" + qs, { headers: await bridgeHeaders() });
              const j = await r.json().catch(() => ({}));
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, target: null, error: String(e.message || e) });
            }
            break;
          }
          case "getNativeScrapeTarget": {
            try {
              const platform = String(msg.platform || "").trim().toLowerCase();
              const qs = new URLSearchParams({ platform });
              const r = await fetch(base + "/social/native-scrape-target?" + qs.toString(), { headers: await bridgeHeaders() });
              const j = await r.json().catch(() => ({}));
              const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
              if (r.ok && tabId !== null && j.target && j.target.id != null) {
                await chrome.storage.local.set({
                  [`ucNativeScrapeTarget:${tabId}`]: {
                    platform,
                    id: Number(j.target.id),
                    url: String(j.target.target_url || ""),
                    username: j.target.username || null
                  }
                });
              }
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, target: null, error: String(e.message || e) });
            }
            break;
          }
          case "getNativeScrapeState": {
            try {
              const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
              if (tabId === null) {
                sendResponse({ ok: true, target: null });
                break;
              }
              const key = `ucNativeScrapeTarget:${tabId}`;
              const stored = await chrome.storage.local.get([key]);
              const target = stored && stored[key] ? stored[key] : null;
              if (target && msg.platform && target.platform !== String(msg.platform).toLowerCase()) {
                await chrome.storage.local.remove([key]);
                sendResponse({ ok: true, target: null });
              } else {
                sendResponse({ ok: true, target });
              }
            } catch (e) {
              sendResponse({ ok: false, target: null, error: String(e.message || e) });
            }
            break;
          }
          case "clearNativeScrapeState": {
            try {
              const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
              if (tabId !== null) await chrome.storage.local.remove([`ucNativeScrapeTarget:${tabId}`]);
              sendResponse({ ok: true });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "nativeScrape": {
            try {
              const r = await fetch(base + "/social/native-scrape", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: msg.platform,
                  target_id: msg.target_id ?? null,
                  page_url: msg.page_url,
                  username: msg.username || null,
                  status: msg.status || "success",
                  items: Array.isArray(msg.items) ? msg.items : []
                }))
              });
              const j = await r.json().catch(() => ({}));
              const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
              if ((r.ok || r.status === 409) && tabId !== null && msg.target_id != null) {
                await chrome.storage.local.remove([`ucNativeScrapeTarget:${tabId}`]);
              }
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "browserMediaRevisitResult": {
            try {
              const r = await fetch(base + "/social/browser-revisit-result", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: msg.platform,
                  content_id: msg.content_id,
                  claim_attempt: msg.claim_attempt ?? null,
                  status: msg.status || "success",
                  reason: msg.reason || null,
                  observed: msg.observed ?? null,
                  stored: msg.stored ?? null,
                  username: msg.username || null
                }))
              });
              const j = await r.json().catch(() => ({}));
              if (r.ok && typeof j.accepted === "boolean") {
                await clearBrowserRevisitWatchdog("browser", String(msg.platform || "").toLowerCase(), String(msg.content_id || ""), msg.claim_attempt == null ? null : Number(msg.claim_attempt));
              }
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "tiktokRevisitResult": {
            try {
              const r = await fetch(base + "/social/tiktok-revisit-result", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  content_id: msg.content_id,
                  claim_attempt: msg.claim_attempt ?? null,
                  status: msg.status || "success",
                  reason: msg.reason || null,
                  observed: msg.observed ?? null,
                  stored: msg.stored ?? null,
                  username: msg.username || null
                }))
              });
              const j = await r.json().catch(() => ({}));
              if (r.ok && typeof j.accepted === "boolean") {
                await clearBrowserRevisitWatchdog("tiktok", "tiktok", String(msg.content_id || ""), msg.claim_attempt == null ? null : Number(msg.claim_attempt));
              }
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "ingest": {
            try {
              const platform = msg.platform || "instagram";
              const allItems = Array.isArray(msg.items) ? msg.items : [];
              const urlItems = allItems.filter((it) => !(it && it.browser_upload_only === true));
              const uploadCandidateCount = allItems.filter(shouldBrowserUploadMedia).length;
              const tiktokUploadOnlyProgress = platform === "tiktok" && allItems.length > 0 && urlItems.length === 0;
              const r = await fetch(base + "/social/ingest", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform,
                  username: msg.username,
                  collection_surface: msg.collection_surface || "unknown",
                  items: urlItems,
                  record_empty: !!msg.record_empty || tiktokUploadOnlyProgress,
                  probe_reason: msg.probe_reason || (tiktokUploadOnlyProgress ? "browser_upload_candidates_queued" : null),
                  probe_meta: msg.probe_meta || (tiktokUploadOnlyProgress ? {
                    media_candidates: allItems.length,
                    browser_upload_candidates: uploadCandidateCount
                  } : null)
                }))
              });
              const j = await r.json().catch(() => ({}));
              const senderTabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
              const uploadAndLog = async () => {
                const upload = await uploadBrowserMediaCandidates(base, msg, allItems, senderTabId);
                await log("info", `\u{1F4E5} ${platform} \xB7 ${msg.username} \xB7 ${j.accepted ?? urlItems.length} URL media queued, ${upload.stored}/${upload.attempted} browser-uploaded`);
                return upload;
              };
              if (platform === "tiktok" && uploadCandidateCount > 0 && !hasActiveBrowserMediaRevisit(allItems)) {
                uploadAndLog().catch((err) => log("warn", `TikTok async browser-upload failed: ${err && err.message ? err.message : err}`));
                sendResponse({
                  ok: r.ok,
                  upload: {
                    queued: uploadCandidateCount,
                    attempted: 0,
                    deferred: uploadCandidateCount,
                    stored: 0,
                    accepted: 0,
                    saved: 0,
                    deduped: 0,
                    async: true
                  }
                });
              } else {
                const upload = await uploadAndLog();
                sendResponse({ ok: r.ok, upload });
              }
            } catch (e) {
              await log("error", `ingest ${msg.username} failed: ${e.message}`);
              sendResponse({ ok: false, error: String(e) });
            }
            break;
          }
          case "discover": {
            try {
              const r = await fetch(base + "/social/discover", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({ platform: msg.platform || "instagram", source: msg.source, hop: msg.hop, discovered: msg.discovered }))
              });
              const j = await r.json().catch(() => ({}));
              await log("info", `\u{1F578} ${msg.platform || "instagram"} \xB7 spider from ${msg.source} (hop ${msg.hop}) \xB7 +${j.added ?? "?"} new accounts`);
              sendResponse({ ok: r.ok });
            } catch (e) {
              await log("error", `discover failed: ${e.message}`);
              sendResponse({ ok: false, error: String(e) });
            }
            break;
          }
          case "targetStatus": {
            try {
              const r = await fetch(base + "/social/target-status", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: msg.platform || "instagram",
                  username: msg.username,
                  status: msg.status,
                  reason: msg.reason || null
                }))
              });
              sendResponse({ ok: r.ok });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "posts": {
            try {
              const r = await fetch(base + "/social/posts", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: msg.platform || "instagram",
                  username: msg.username,
                  collection_surface: msg.collection_surface || "unknown",
                  posts: msg.posts
                }))
              });
              const j = await r.json().catch(() => ({}));
              await log("info", `\u{1F4DD} ${msg.platform || "instagram"} \xB7 ${msg.username} \xB7 ${j.saved ?? msg.posts.length} post(s) w/ captions+counts`);
              sendResponse({ ok: r.ok });
            } catch (e) {
              await log("error", `posts failed: ${e.message}`);
              sendResponse({ ok: false });
            }
            break;
          }
          case "comments": {
            try {
              const r = await fetch(base + "/social/comments", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({ platform: msg.platform || "instagram", post_id: msg.post_id, comments: msg.comments }))
              });
              const j = await r.json().catch(() => ({}));
              await log("info", `\u{1F4AC} ${msg.platform || "instagram"} \xB7 post ${msg.post_id} \xB7 ${j.saved ?? "?"} comment(s)`);
              sendResponse({ ok: r.ok });
            } catch (e) {
              await log("error", `comments failed: ${e.message}`);
              sendResponse({ ok: false });
            }
            break;
          }
          case "seed": {
            try {
              const r = await fetch(base + "/social/seed", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({ platform: msg.platform || "instagram", users: msg.users }))
              });
              const j = await r.json().catch(() => ({}));
              await log("info", `self-seed: +${j.added ?? "?"} seed target(s)`);
              sendResponse({ ok: r.ok });
            } catch (e) {
              sendResponse({ ok: false });
            }
            break;
          }
          case "profile": {
            try {
              const r = await fetch(base + "/social/profile", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: msg.platform || "instagram",
                  profile: msg.profile,
                  owner: msg.owner || null
                }))
              });
              sendResponse({ ok: r.ok });
            } catch (e) {
              sendResponse({ ok: false });
            }
            break;
          }
          case "users": {
            try {
              const r = await fetch(base + "/social/users", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({ platform: msg.platform || "instagram", context: msg.context || "seen", owner: msg.owner || null, users: msg.users }))
              });
              const j = await r.json().catch(() => ({}));
              await log("info", `\u{1F464} ${msg.platform || "instagram"} \xB7 +${j.recorded ?? "?"} users (via ${msg.context || "seen"})`);
              sendResponse({ ok: r.ok });
            } catch (e) {
              await log("error", `users failed: ${e.message}`);
              sendResponse({ ok: false });
            }
            break;
          }
          case "tagged_in": {
            try {
              const r = await fetch(base + "/social/ig-tagged-in", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: msg.platform || "instagram",
                  username: msg.username || null,
                  tagged_in: msg.tagged_in || []
                }))
              });
              const j = await r.json().catch(() => ({}));
              await log("info", `\u{1F3F7}\uFE0F ${msg.platform || "instagram"} \xB7 +${j.saved ?? "?"} tagged_in relationship(s)`);
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              await log("error", `tagged_in failed: ${e.message}`);
              sendResponse({ ok: false });
            }
            break;
          }
          case "getStravaRouteQueue": {
            try {
              const limit = Math.max(1, Math.min(Number(msg.limit || 1), 10));
              const owner = String(msg.owner || msg.account || "").trim();
              const accountQuery = owner ? `&account=${encodeURIComponent(owner)}` : "";
              const query = `?limit=${limit}${accountQuery}`;
              let result;
              try {
                const ctl = await controlBase();
                result = await fetchJsonWithTimeout(ctl + `/strava/route-capture-queue${query}`);
              } catch (e) {
                result = await fetchJsonWithTimeout(base + `/social/strava-route-queue${query}`, 3e4, await bridgeHeaders());
              }
              sendResponse({ ok: result.response.ok, ...result.json });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e), items: [] });
            }
            break;
          }
          case "stravaRouteVisit": {
            try {
              const r = await fetch(base + "/social/strava-route-visit", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  activity_id: msg.activity_id,
                  activity_url: msg.activity_url || null,
                  url: msg.url || null,
                  status: msg.status || "observed",
                  owner: msg.owner || msg.account || null
                }))
              });
              const j = await r.json().catch(() => ({}));
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "strava_streams": {
            try {
              const pointCount = msg.point_count || msg.streams && msg.streams.latlng && msg.streams.latlng.length || 0;
              const r = await fetch(base + "/social/strava-streams", {
                method: "POST",
                headers: { "Content-Type": "application/json", ...await bridgeHeaders() },
                body: JSON.stringify(withExtensionVersion({
                  platform: "strava",
                  activity_id: msg.activity_id,
                  request_url: msg.request_url || msg.url || null,
                  http_status: msg.http_status || null,
                  owner: msg.owner || msg.account || null,
                  streams: msg.streams || {},
                  point_count: pointCount
                }))
              });
              const j = await r.json().catch(() => ({}));
              if (j.stored) await log("info", `\u{1F5FA} strava \xB7 activity ${msg.activity_id} \xB7 route ${j.point_count || pointCount} point(s) captured`);
              else if (j.rate_limit_recorded) await log("warn", `strava \xB7 activity ${msg.activity_id} \xB7 HTTP ${msg.http_status} route stream recorded`);
              else if (j.reason === "no_route_points") await log("warn", `strava \xB7 activity ${msg.activity_id} \xB7 no GPS points returned; pausing retries`);
              sendResponse({ ok: r.ok, ...j });
            } catch (e) {
              await log("error", `strava route capture failed: ${e.message}`);
              sendResponse({ ok: false, error: String(e.message || e) });
            }
            break;
          }
          case "pageHealth": {
            if (msg.status === "recoverable_error_shell") {
              sendResponse(await schedulePageRecovery(base, msg, sender));
            } else if (msg.status === "healthy") {
              sendResponse({ ok: true });
              await clearPageRecoveryForTab(sender && sender.tab ? sender.tab.id : null, "healthy");
              await recordPageHealth(base, msg, sender, { recovery_scheduled: false });
            } else {
              sendResponse({ ok: true });
              await recordPageHealth(base, msg, sender, { recovery_scheduled: false });
            }
            break;
          }
          case "swFetchProxy": {
            try {
              const path = String(msg.path || "");
              const payload = msg.payload || {};
              if (!path.startsWith("/")) {
                sendResponse({ ok: false, error: "invalid path" });
                break;
              }
              let finalPayload = withExtensionVersion(payload);
              if (path === "/social/browser-heartbeat" && sender && sender.tab && Number.isFinite(sender.tab.id)) {
                finalPayload = { ...finalPayload, tab_id: sender.tab.id };
              }
              const proxied = await postJsonWithTimeout(
                base + path,
                finalPayload,
                SCRAPER_HEARTBEAT_TIMEOUT_MS
              );
              let parsedBody = null;
              try {
                parsedBody = proxied && proxied.body ? JSON.parse(proxied.body) : null;
              } catch (_) {
              }
              sendResponse({
                ok: !!(proxied && proxied.response && proxied.response.ok),
                status: proxied && proxied.response ? proxied.response.status : 0,
                body: parsedBody
              });
            } catch (e) {
              sendResponse({ ok: false, error: String(e && e.message || e) });
            }
            break;
          }
          case "wall": {
            const mins = msg.mins || 45;
            await setStatus({ cooldownUntil: Date.now() + mins * 6e4 });
            const account = String(msg.account || msg.owner || "").trim();
            const who = account ? `/${account}` : "";
            const reason = msg.reason ? ` (${msg.reason})` : "";
            await log("warn", `\u26A0\uFE0F ${msg.platform || "?"}${who} throttle wall${reason} \u2014 loop sleeping ${mins}m`);
            sendResponse({ ok: true });
            break;
          }
          case "loopStatus":
          case "tabReady":
          case "cycleReport":
          case "log":
            sendResponse({ ok: true });
            break;
          case "getPlatforms":
            sendResponse(await platformStatuses());
            break;
          case "tabBudget":
            sendResponse(await assertBrowserTabBudget(msg.reason || "diagnostics"));
            break;
          case "diagnostics": {
            const stored = await chrome.storage.local.get(["ucStatus", LOG_KEY, "ingestBase"]);
            sendResponse({
              ok: true,
              id: chrome.runtime.id,
              version: extensionVersion(),
              ingestBase: stored.ingestBase || DEFAULT_INGEST,
              status: stored.ucStatus || {},
              log: (stored[LOG_KEY] || []).slice(-20)
            });
            break;
          }
          case "testIngest": {
            sendManualIngestProbe().then((result) => {
              reportScraperTabHeartbeats("manual_ingest_probe").catch((e) => log("warn", `manual scraper heartbeat fan-out failed: ${e && e.message ? e.message : e}`));
              return result;
            }).then(sendResponse);
            return;
          }
          case "openPlatform": {
            const p = (globalThis.UC_PLATFORMS || []).find((x) => x.id === msg.id);
            sendResponse(p ? await openOrFocus(p, { active: true }) : { error: "unknown platform" });
            break;
          }
          case "openAll": {
            let opened = 0, focused = 0, errors = 0, first = true;
            const { activeIds } = await scraperTabSelection();
            for (const p of scraperPlatforms().filter((platform) => activeIds.has(platform.id))) {
              const r = await openOrFocus(p, { active: first });
              first = false;
              if (r.opened) opened++;
              else if (r.focused) focused++;
              else errors++;
            }
            await log("info", `open-scheduled: ${opened} opened, ${focused} already open${errors ? ", " + errors + " failed" : ""}`);
            sendResponse({ opened, focused, errors });
            break;
          }
          case "refreshScraperTabs": {
            const result = await refreshScraperTabs({
              bypassCache: msg.bypassCache !== false,
              force: true,
              reason: msg.reason || "manual_tabs_page"
            });
            await reportScraperTabHeartbeats("manual_refresh_tabs").catch((e) => log("warn", `manual refresh heartbeat failed: ${e && e.message ? e.message : e}`));
            sendResponse(result);
            break;
          }
          case "scrapeNow":
            scrapeNow().then(sendResponse);
            return;
          default:
            sendResponse({ ok: false, error: "unknown message" });
        }
      } catch (e) {
        const err = String(e && e.message ? e.message : e);
        await log("error", `message ${msg && msg.type ? msg.type : "unknown"} failed: ${err}`);
        sendResponse({ ok: false, error: err });
      }
    })();
    return true;
  });
  async function scrapeNow() {
    await log("info", "manual 'Start/Resume loop' clicked");
    await setStatus({ cooldownUntil: 0 });
    setTimeout(() => {
      ensureLoops("manual").catch((e) => log("warn", `manual loop nudge failed: ${e && e.message ? e.message : e}`));
    }, 0);
    return { ok: true, scheduled: true };
  }
  async function consumeReloadIntent() {
    let intent = null;
    try {
      const found = await chrome.storage.local.get(RELOAD_INTENT_KEY);
      intent = found && found[RELOAD_INTENT_KEY];
    } catch (e) {
    }
    if (!intent || !intent.requested_at) return false;
    const ageMs = Date.now() - Number(intent.requested_at || 0);
    try {
      await chrome.storage.local.remove(RELOAD_INTENT_KEY);
    } catch (e) {
    }
    if (!Number.isFinite(ageMs) || ageMs < 0 || ageMs > 10 * 60 * 1e3) {
      await log("warn", "ignored stale extension reload intent");
      return false;
    }
    await log("info", "extension reload intent consumed; hard-refreshing scraper tabs");
    setTimeout(() => {
      (async () => {
        const openIds = Array.isArray(intent.open_ids) ? intent.open_ids.slice(0, 20) : [];
        for (const id of openIds) {
          const p = platformById(id);
          if (p) {
            await openOrFocus(p, { active: false }).catch((e) => log("warn", `reload intent open ${id} failed: ${e && e.message ? e.message : e}`));
            await _sleep(900);
          }
        }
        await runStartupRecovery("manual_extension_reload", {
          force: intent && intent.force_open_all === true,
          openTabs: intent && intent.force_open_all === true,
          refreshTabs: intent && intent.force_refresh_tabs !== false,
          refreshForce: true,
          refreshGapMs: 1500,
          retries: 3
        });
        if (intent && intent.force_scrape) {
          await ensureLoops("manual_extension_reload_scrape").catch((e) => log("warn", `reload intent scrape nudge failed: ${e && e.message ? e.message : e}`));
        }
        if (intent && intent.force_test) {
          await sendManualIngestProbe().catch((e) => log("warn", `reload intent ingest probe failed: ${e && e.message ? e.message : e}`));
          await reportScraperTabHeartbeats("manual_extension_reload_probe").catch((e) => log("warn", `reload intent scraper heartbeat failed: ${e && e.message ? e.message : e}`));
        }
      })().catch((e) => log("warn", `reload-intent recovery failed: ${e && e.message ? e.message : e}`));
    }, 500);
    return true;
  }
  async function rememberExtensionVersion() {
    const version = extensionVersion() || "?";
    try {
      const found = await chrome.storage.local.get(LOADED_VERSION_KEY);
      const previous = found && found[LOADED_VERSION_KEY] ? String(found[LOADED_VERSION_KEY]) : null;
      if (previous !== version) {
        await chrome.storage.local.set({ [LOADED_VERSION_KEY]: version });
        return { changed: true, previous, version };
      }
      return { changed: false, previous, version };
    } catch (e) {
      return { changed: false, previous: null, version };
    }
  }
  (async () => {
    try {
      await setStatus({ swStartedAt: Date.now() });
      await log("info", "service worker active");
      const versionState = await rememberExtensionVersion();
      const consumed = await consumeReloadIntent().catch((e) => {
        log("warn", `reload intent handling failed: ${e && e.message ? e.message : e}`);
        return false;
      });
      if (!consumed) {
        if (versionState.changed) {
          const from = versionState.previous || "unknown";
          await log("info", `extension version changed ${from} -> ${versionState.version}; hard-refreshing scraper tabs`);
          setTimeout(() => {
            runStartupRecovery("version_changed", { force: true, refreshTabs: true, refreshGapMs: 1500, retries: 3 }).catch((e) => log("warn", `version-change recovery failed: ${e && e.message ? e.message : e}`));
          }, 500);
        } else {
          await runStartupRecovery("warm_start", { force: false, refreshTabs: false, retries: 2 });
        }
      }
    } catch (e) {
      try {
        _reportSwCrash({ kind: "warm_start_throw", message: e && e.message, stack: e && e.stack });
      } catch (_) {
      }
      try {
        await log("warn", `warm-start crashed: ${e && e.message ? e.message : e}`);
      } catch (_) {
      }
    }
  })();
})();
//# sourceMappingURL=background.js.map
