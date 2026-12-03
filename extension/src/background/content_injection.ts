// @ts-nocheck — background safety net for content-script presence.
//
// BELT-AND-SUSPENDERS re-injection. The declared content script (manifest
// content_scripts → dist/content.js, ISOLATED world, run_at document_idle)
// normally injects itself on every page load/navigation, and the existing
// reload-based recovery (tab_recovery.ts → refreshTabForMissingContentScript)
// respawns it after an extension reload by reloading the scraper tabs.
//
// This module adds a LIGHTER, reload-free recovery: probe each open scraper
// tab's ISOLATED world for the content-script liveness flag and, only if it is
// absent, re-inject dist/content.js via chrome.scripting.executeScript into the
// DEFAULT (isolated) world — the same world the manifest uses. We NEVER inject
// into the MAIN world: a main-world copy can't use chrome.runtime messaging,
// double-collects via direct fetch, and leaves a stray "version unknown"
// duplicate (the exact artifact that caused the 2026-12 misdiagnosis).
//
// Why re-injection is safe here: dist/content.js is a single self-contained
// esbuild IIFE (no global-scope declarations), so a second executeScript runs
// in a fresh scope with no "const redeclaration" error, and content.ts's
// install-guard (globalThis.__UC_CONTENT_SCRIPT_ACTIVE__ supersede + the
// `while (LOOP_RUNNING && ucContentScriptCurrent())` loop gate) stops any
// superseded instance. After an extension reload the old isolated world is
// destroyed, so the probe sees no flag and we re-inject cleanly.
import { platformForTabUrl } from "./heartbeat.js";
import { scraperUrlPatterns } from "./page_recovery.js";
import { log } from "../shared/log.js";
import { scraperTabSelection, selectCanonicalScraperTabRows } from "./tab_selection.js";

export const CONTENT_SCRIPT_FILE = "dist/content.js";

// Per-tab debounce so a page that refuses to keep the script (login wall,
// hostile CSP, crashed renderer) can't be re-injected in a tight loop.
export const CONTENT_INJECT_DEBOUNCE_MS = 60 * 1000;
export const _lastContentInjectByTab = {};

// A URL executeScript can actually inject into.
function injectableScraperUrl(url) {
  const u = String(url || "");
  if (!/^https:\/\//i.test(u)) return false;
  if (/chrome-error:\/\/|chromewebdata/i.test(u)) return false;
  return true;
}

// Runs IN the tab's ISOLATED world (executeScript default world === the
// manifest content-script world). Returns true only when a live content
// script is present and still marked running.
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
      func: _contentScriptLivenessProbe,
    });
    return !!(results && results[0] && results[0].result === true);
  } catch (e) {
    // Discarded/crashed tab or a page we can't script — treat as "unknown";
    // the caller skips injection rather than hammering an un-injectable page.
    return null;
  }
}

async function _injectContentScript(tabId) {
  await chrome.scripting.executeScript({
    target: { tabId, allFrames: false },
    files: [CONTENT_SCRIPT_FILE],
    // DEFAULT world (isolated) — intentionally NOT { world: "MAIN" }.
  });
}

// Probe every open, active-platform scraper tab and re-inject the content
// script into any that has gone silent, WITHOUT reloading the page. Safe to
// call from the watchdog alarm and from startup recovery. Returns the number
// of tabs re-injected.
export async function ensureContentScriptsInjected(reason) {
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
    if (active === true || active === null) continue; // alive, or un-injectable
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
        `${browserErrorDocument ? "content script re-inject skipped on browser error page" : "content script re-inject failed"} for tab ${tab.id}: ${error}`,
      );
    }
  }
  return injected;
}
