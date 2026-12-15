import json
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

# Baseline extension bundle sizes captured after step 6 of
# docs/plans/extension-bundler.md (final rebuild before step 7 landed).
# Step 17 adds a bundle-size budget: content.js and background.js must not
# grow more than 10% between commits without a deliberate baseline update.
_BUNDLE_SIZE_BASELINE_BYTES = {
    # The checked-in content bundle already exceeded the original baseline's
    # 10% budget. Reset to the measured size after the follow-first guard; the
    # code change below reduces the prior bundle by 590 bytes.
    # Reset after the bridge-secret header rollout (v1.23.126): every bridge
    # fetch now awaits bridgeHeaders(), which adds the storage read + header
    # spread to background.js.
    # Reset after adding resident feed DOM harvesting for Instagram and silent-zero yield detection
    # Reset after wiring IG post-page + TikTok video-page comment harvesting
    # (shared/social_comments.ts; instagram_comments/tiktok_comments were dead).
    "content.js": 276_760,
    # Reset after adding content_injection safety net + main-world blob: URL relay + upload prioritization
    "background.js": 155_772,
}
_BUNDLE_SIZE_BUDGET_MULTIPLIER = 1.10


def _content_source() -> str:
    """All content-script module sources concatenated (split phase 2)."""
    parts = []
    for rel in ["extension/src/content.ts", *sorted(
        str(p.relative_to(ROOT)) for p in (ROOT / "extension/src/content").glob("*.ts")
    )]:
        parts.append((ROOT / rel).read_text(encoding="utf-8"))
    return "\n".join(parts)


def _read(relpath: str) -> str:
    # Bundler output lives under extension/dist/ (see
    # docs/plans/extension-bundler.md step 3). The pre-bundle test paths
    # (extension/<name>.js) are redirected here so every historical
    # assertion continues to parse whatever manifest.json actually
    # references. HTML pages and non-JS assets are left untouched.
    #
    # esbuild lowers module-level `const` to `var` when bundling into an
    # IIFE and annotates pure factory calls with `/* @__PURE__ */`. The
    # historical tests were written against the raw source, so we reverse
    # those two transformations here — heuristics only, keyed on the
    # deterministic 2-space indent esbuild uses at module scope. Numeric
    # literals aren't rewritten because esbuild's number simplifications
    # (`30000` -> `3e4`) are hard to reverse safely; the small number of
    # tests that assert exact numeric literals may need per-test tweaks.
    if (
        relpath.startswith("extension/")
        and relpath.endswith(".js")
        and not relpath.startswith("extension/dist/")
    ):
        relpath = "extension/dist/" + relpath[len("extension/"):]
    target = ROOT / relpath
    if target.is_dir():
        return "\n".join(file.read_text(encoding="utf-8") for file in sorted(target.rglob("*.py")))
    content = target.read_text(encoding="utf-8")
    if relpath.startswith("extension/dist/") and relpath.endswith(".js"):
        content = _normalize_bundle_output(content)
    return content


_BUNDLE_VAR_TO_CONST_RE = re.compile(r"^(  )var (\w+ = )", flags=re.MULTILINE)
_BUNDLE_PURE_ANNOTATION_RE = re.compile(r"/\* @__PURE__ \*/ ")
_BUNDLE_SCI_NOTATION_RE = re.compile(r"\b(\d+)e(\d+)\b")


def _normalize_bundle_output(content: str) -> str:
    """Reverse the deterministic transformations esbuild applies at bundle
    time so pre-bundle tests keep asserting source-level patterns."""
    content = _BUNDLE_VAR_TO_CONST_RE.sub(r"\1const \2", content)
    content = _BUNDLE_PURE_ANNOTATION_RE.sub("", content)
    # Un-simplify scientific notation for small integers so that
    # `30000` / `45000` etc. survive as decimal literals. Only expand
    # values that fit in 12 digits — anything larger stays scientific.
    def _expand(match: re.Match) -> str:
        mantissa, exponent = match.group(1), int(match.group(2))
        if exponent + len(mantissa) > 12:
            return match.group(0)
        return mantissa + ("0" * exponent)
    content = _BUNDLE_SCI_NOTATION_RE.sub(_expand, content)
    return content


def test_extension_expected_version_matches_manifest():
    manifest = json.loads(_read("extension/manifest.json"))
    compose = _read("docker/docker-compose.yml")

    versions = re.findall(r'UC_EXTENSION_EXPECTED_VERSION:\s*"([^"]+)"', compose)

    assert versions
    assert set(versions) == {manifest["version"]}
    assert json.loads(_read("extension/package.json"))["version"] == manifest["version"]
    lock = json.loads(_read("extension/package-lock.json"))
    assert lock["version"] == lock["packages"][""]["version"] == manifest["version"]


def test_rotator_scrape_config_uses_the_dashboard_control_plane():
    source = _read("extension/background.js")

    assert 'const control = await controlBase();' in source
    assert 'fetch(control + "/social/scrape-config", { signal: ctrl.signal })' in source
    assert 'platformScrapeDisabled(platform, base)' not in source


def test_fast_message_reply_closes_the_response_channel():
    source = (ROOT / "extension/src/background.ts").read_text(encoding="utf-8")
    fast_path = source.split('const fastReplyTypes = new Set', 1)[1].split('  (async () => {\n    try {\n      const base = await ingestBase();', 1)[0]

    assert 'sendResponse({ ok: true });' in fast_path
    assert 'return false;' in fast_path


def test_async_message_router_keeps_response_channel_open():
    source = (ROOT / "extension/src/background.ts").read_text(encoding="utf-8")
    router = source.split('chrome.runtime.onMessage.addListener', 1)[1].split('async function scrapeNow', 1)[0]

    assert router.rstrip().endswith('return true;\n});')


def test_tab_loop_uses_all_session_cookie_origins():
    source = (ROOT / "extension/src/background/loops.ts").read_text(encoding="utf-8")

    assert "const urls = [p.cookieUrl, ...(p.cookieUrls || [])].filter(Boolean);" in source



def test_extension_endpoints_reject_remote_http_before_sending_the_bridge_secret():
    source = (ROOT / "extension/src/shared/ingest_client.ts").read_text(encoding="utf-8")

    assert 'export function safeEndpointBase(value: unknown, fallback: string): string' in source
    assert 'url.protocol !== "https:" && !(url.protocol === "http:" && isLoopback)' in source
    assert 'host === "127.0.0.1" || host === "localhost"' in source
    assert 'safeEndpointBase(ingestBase, DEFAULT_INGEST)' in source
    assert 'safeEndpointBase(controlBase, DEFAULT_CONTROL)' in source


def test_browser_pacing_uses_control_plane_source_rest_windows():
    content = (ROOT / "extension/src/content.ts").read_text(encoding="utf-8")
    background = (ROOT / "extension/src/background/scrape_config.ts").read_text(encoding="utf-8")

    assert "function pacingCycleRestMs(platformId, pacing)" in content
    assert "await sleep(pacingCycleRestMs(p.id, pacing))" in content
    assert "...profile, mode: \"cooldown\"" in background


def test_follow_sweep_state_does_not_abort_on_origin_storage_quota():
    content = (ROOT / "extension/src/content/shared.ts").read_text(encoding="utf-8")
    storage = (ROOT / "extension/src/shared/storage_helpers.ts").read_text(encoding="utf-8")
    follow_sweep = content.split("async function maybeSweepFollowGraph", 1)[1]

    assert "export const lsSet = (k: string, v: string): boolean" in storage
    assert "export const lsRemove = (k: string): boolean" in storage
    assert follow_sweep.count("lsSet(stateKey,") == 2
    assert "lsSet(lastKey, String(now))" in follow_sweep
    assert follow_sweep.count("return false;") >= 4
    assert "lsRemove(stateKey)" in follow_sweep
    assert "localStorage.setItem(stateKey" not in follow_sweep
    assert "localStorage.setItem(lastKey" not in follow_sweep


def test_tiktok_profile_canary_only_reads_an_existing_profile_page():
    source = (ROOT / "extension/src/content/tiktok.ts").read_text(encoding="utf-8")

    assert 'tiktok_profile_dom_canary' in source
    assert 'platform: "tiktok", profile' in source
    assert 'data-e2e="followers-count"' in source


def test_snapchat_profile_canary_only_reads_an_existing_public_profile_page():
    source = (ROOT / "extension/src/content.ts").read_text(encoding="utf-8")

    assert 'snapchat_public_profile_dom_canary' in source
    assert 'meta[property="og:image"]' in source
    assert 'platform: "snapchat"' in source
    assert 'location.href = String(target.target_url)' not in source[source.index('const snapchat = {'):source.index('const airbnb = {')]


def test_content_script_has_install_guard_for_manifest_reload():
    content = _read("extension/content.js").strip()
    # esbuild wraps every bundle in "use strict"; then an outer IIFE, and
    # appends a "//# sourceMappingURL=" trailer. Strip the trailer so the
    # content-script install-guard idiom (inner IIFE) is what the
    # startswith/endswith below assert. The install-guard identifiers
    # further down catch any regression in the source-level idiom itself.
    content = re.sub(r"\s*//# sourceMappingURL=[^\n]*\s*$", "", content).strip()

    assert content.startswith('"use strict";')
    assert "(() => {" in content
    assert content.endswith("})();")
    assert "const UC_CONTENT_INSTALL_ID" in content
    assert "UC_CONTENT_STATE.running = false" in content
    assert "UC_CONTENT_STATE.superseded_by" in content
    assert "function ucContentScriptCurrent()" in content
    assert "while (LOOP_RUNNING && ucContentScriptCurrent())" in content


def test_x_twitter_alias_is_registered_for_tabs_and_background():
    background = (ROOT / "extension/src/shared/platforms.ts").read_text(encoding="utf-8")
    platforms = _read("extension/platforms.js")

    assert 'aliasHosts: ["twitter.com"]' in background
    assert 'aliasHosts: ["twitter.com"]' in platforms
    assert 'id: "x",' in background
    assert 'id: "x",' in platforms
    assert next(line for line in background.splitlines() if 'id: "x"' in line).rstrip().endswith("scraper: true },")
    assert next(line for line in platforms.splitlines() if 'id: "x"' in line).rstrip().endswith("scraper: true },")


def test_social_tabs_show_verified_sessions_separately_from_collection_evidence():
    platforms = (ROOT / "extension/src/shared/platforms.ts").read_text(encoding="utf-8")
    background = (ROOT / "extension/src/background/loops.ts").read_text(encoding="utf-8")
    tabs = (ROOT / "extension/src/tabs.ts").read_text(encoding="utf-8")

    assert 'cookie: "__Host-sc-a-auth-session"' in platforms
    assert 'cookie: "_aat"' in platforms
    assert "cookieUrls:" in platforms
    assert "const urls = [p.cookieUrl, ...(p.cookieUrls || [])].filter(Boolean);" in background
    assert "signed in · session verified" in tabs
    assert "Collection receipts are separate evidence." in tabs


def test_browser_only_instagram_does_not_export_session_cookies():
    background = (ROOT / "extension/src/background.ts").read_text(encoding="utf-8")
    tabs = (ROOT / "extension/src/tabs.ts").read_text(encoding="utf-8")
    tabs_html = (ROOT / "extension/tabs.html").read_text(encoding="utf-8")

    assert "function syncCookies" not in background
    assert 'case "syncBrowserSessions"' not in background
    assert "/social/cookies" not in background
    assert 'id="syncSessions"' not in tabs_html
    assert 'type: "syncBrowserSessions"' not in tabs


def test_x_is_auto_managed_by_scraper_tab_recovery():
    background = _read("extension/background.js")
    tabs_js = _read("extension/tabs.js")

    assert 'const AUTO_SCRAPER_PLATFORM_IDS = new Set(["instagram", "threads", "tiktok", "lemon8", "x", "facebook", "strava", "pinterest", "snapchat", "airbnb", "bluesky", "youtube"])' in background
    assert "p.scraper && AUTO_SCRAPER_PLATFORM_IDS.has(p.id)" in background
    open_all_block = background.split('case "openAll":', 1)[1].split('case "refreshScraperTabs":', 1)[0]
    reload_intent_block = background.split("const openIds = Array.isArray(intent.open_ids)", 1)[1].split(
        "await runStartupRecovery",
        1,
    )[0]
    assert "scraperTabSelection()" in open_all_block
    assert "scraperPlatforms().filter((platform) => activeIds.has(platform.id))" in open_all_block
    assert "globalThis.UC_PLATFORMS" not in open_all_block
    assert "const p = platformById(id);" in reload_intent_block
    assert 'const expandedOverride = params.get("expanded")' not in tabs_js
    assert "Six resident social tabs stay open: four permanent and two rotating" in tabs_js


def test_lemon8_runs_as_visible_scraper_alongside_headless_collector():
    background = _read("extension/background.js")
    platforms = _read("extension/platforms.js")
    content = _read("extension/content.js")

    for text in (background, platforms):
        assert '"https://www.lemon8-app.com/feed/foryou"' in text
        lemon8_line = next(line for line in text.splitlines() if 'id: "lemon8"' in line)
        assert "extraUrls" not in lemon8_line
        assert "scraper: true" in lemon8_line
    assert '"lemon8", "x"' in background
    assert "function lemon8TopicFromHref" in content
    assert 'return topic ? "topic_" + topic : "topic";' in content


def test_scraper_tabs_are_limited_to_scheduler_selected_platforms():
    background = _read("extension/background.js")
    platforms = _read("extension/platforms.js")
    tabs_html = _read("extension/tabs.html")
    tabs_js = _read("extension/tabs.js")

    for text in (background, platforms):
        tiktok_line = next(line for line in text.splitlines() if 'id: "tiktok"' in line)
        assert 'url: "https://www.tiktok.com/following"' in tiktok_line
        assert "optionalExtraUrls" not in tiktok_line

    ensure_block = background.split("async function ensureScraperTabsOpen", 1)[1].split(
        "async function refreshScraperTabs",
        1,
    )[0]
    budget_block = background.split("async function browserTabBudgetSnapshot", 1)[1].split(
        "async function assertBrowserTabBudget",
        1,
    )[0]
    assert "return platform && platform.id ? platform.id : null;" in background
    assert "const allowed = 1;" in budget_block
    assert "const BROWSER_RESIDENT_TAB_LIMIT = 6;" in background
    assert 'const BROWSER_RESIDENT_PLATFORM_IDS = ["x", "instagram", "facebook", "threads", "tiktok", "lemon8", "strava", "pinterest", "snapchat", "airbnb"];' in background
    assert 'const BROWSER_ROTATION_PLATFORM_IDS = ["lemon8", "threads", "pinterest", "snapchat", "airbnb", "x"];' in background
    assert "async function scraperTabSelection()" in background
    assert "resident_scraper_tab_budget_exceeded" in budget_block
    assert "inactive_scraper_tab_open" in budget_block
    assert "const keep = selection.rows[0]" in ensure_block
    assert "if (!activeIds.has(p.id))" in ensure_block
    assert "for (const tab of tabs)" in ensure_block
    assert "chrome.tabs.remove(tab.id)" in ensure_block
    assert "platformManagedUrls" not in background
    assert "ucOpenExpandedPlatformTabs" not in background
    assert "ucOpenExpandedPlatformTabs" not in tabs_js
    assert 'id="expandedTabs"' not in tabs_html
    assert "Open scheduled tabs" in tabs_html
    assert "Six resident social tabs stay open: four permanent and two rotating" in tabs_js
    assert "closeDuplicateControlTabs" in tabs_js
    assert 'chrome.tabs.create({ url, pinned: false, ...windowId != null ? { windowId }' in _read("extension/popup.js")


def test_scraper_tab_failover_persists_one_probe_without_preempting_residents():
    source = _read("extension/background.js")
    bundle = _read("extension/background.js")

    assert 'const SCRAPER_TAB_FAILOVER_KEY = "ucScraperTabFailover";' in source
    assert "const SCRAPER_TAB_QUARANTINE_MS = 30 * 60 * 1000;" in source
    assert "const SCRAPER_TAB_PROBE_MS = 15 * 60 * 1000;" in source
    assert "await chrome.storage.local.set({ [SCRAPER_TAB_FAILOVER_KEY]: state });" in source
    assert "if (!probeId)" in source
    assert "!state.evictions[id]" in source
    assert "profile.tab_eligible !== false" in source
    assert "scraper recovery probe succeeded" in source
    assert "scraper recovery probe timed out" in source
    assert "scraper recovery probe re-quarantined" in source
    assert "recovery_probe_tab_budget_exceeded" in bundle
    assert "const { residentIds, activeIds, probeId } = tabSelection;" in bundle


def test_native_scraper_does_not_ingest_unclaimed_home_feed_items():
    content = _read("extension/content.js")
    cycle = content.split("async function nativeScrapeCycle(platform)", 1)[1].split(
        "const pinterest =",
        1,
    )[0]

    assert "if (!target || !target.target_url)" in cycle
    assert "nativePageMatchesTarget(platform, location.href, String(target.target_url))" in cycle
    assert "target_id: null" not in cycle


def test_x_failed_script_url_is_canonicalized():
    background = _read("extension/background.js")
    content = _read("extension/content.js")

    assert 'u.searchParams.has("failedScript")' in background
    assert 'reason: "failed_script_url"' in content
    assert 'location.href = "https://x.com/home"' in content


def test_x_media_collector_handles_full_dom_media_shapes():
    content = _read("extension/content.js")
    x_block = content.split("function xCollectMediaFromRoot", 1)[1].split(
        "function scrapeXProfile",
        1,
    )[0]

    assert 'source[srcset*="pbs.twimg.com"]' in x_block
    assert "urlsFromCssValue" in x_block
    assert '"css_bg"' in x_block
    assert "video_source" in x_block
    assert 'u.searchParams.set("name", "orig")' in content


def test_scraper_refresh_runs_before_dashboard_content_stale_window():
    background = _read("extension/background.js")

    watchdog = re.search(r"const WATCHDOG_MIN = (\d+);", background)
    refresh = re.search(r"const REFRESH_MIN = (\d+);", background)

    assert watchdog
    assert refresh
    assert int(watchdog.group(1)) <= 10
    assert int(refresh.group(1)) < 60


def test_scraper_heartbeat_summary_is_not_blocked_by_recovery():
    background = _read("extension/background.js")
    heartbeat_fn = background.split("async function reportScraperTabHeartbeats", 1)[1].split(
        "async function reportScraperHeartbeatSummary", 1
    )[0]
    page_health_fn = background.split("async function recordPageHealth", 1)[1].split(
        "function recoveryDelayMs", 1
    )[0]

    assert "function scheduleMaybeForceScrapeCycle" in background
    assert "scheduleMaybeForceScrapeCycle(" in heartbeat_fn
    assert "await maybeForceScrapeCycle(" not in heartbeat_fn
    assert "scheduleMaybeForceScrapeCycle(" in page_health_fn
    assert "await maybeForceScrapeCycle(" not in page_health_fn


def test_content_script_recovery_bounds_tab_messages():
    background = _read("extension/background.js")

    assert "const TAB_MESSAGE_TIMEOUT_MS = 30000" in background
    assert "const FORCED_CYCLE_RELOAD_DEBOUNCE_MS = 4 * 60 * 1000" in background
    assert "const FORCED_CYCLE_FAILURE_DEBOUNCE_MS = 90 * 1000" in background
    assert "async function sendTabMessageWithTimeout" in background
    assert background.count("sendTabMessageWithTimeout(") >= 4
    assert 'files: ["content.js"]' not in background
    assert "async function refreshContentScriptAndNudge" in background
    assert "content_script_manifest_refresh_scheduled" in background
    assert "new Error(\"tab message timed out\")" in background
    assert "function isTabMessageTimeout" in background
    no_receiver_block = background.split("function isNoReceiverError", 1)[1].split(
        "function isTabMessageTimeout", 1
    )[0]
    assert "tab message timed out" not in no_receiver_block


def test_tab_message_timeouts_do_not_trigger_receiver_missing_refresh():
    background = _read("extension/background.js")

    assert "forced_cycle_request_timed_out" in background
    assert "content_script_message_timeout" in background
    assert "message_timeout_manifest_refresh" in background
    assert "MESSAGE_TIMEOUT_STALE_RELOAD_SECONDS_BY_PLATFORM" in background
    assert "function messageTimeoutStaleReloadSeconds" in background

    forced_catch = background.split("const messageTimedOut = isTabMessageTimeout(firstErr);", 1)[1].split(
        "await recordServiceWorkerRecovery(base, tab, platform, \"forced_cycle_request_failed\"",
        1,
    )[0]
    ensure_catch = background.split("if (platform && messageTimedOut)", 1)[1].split(
        "else if (platform && receiverMissing)",
        1,
    )[0]

    assert "return;" in forced_catch
    assert "contentAgeSeconds >= staleReloadSeconds" in forced_catch
    assert "\"message_timeout_content_stale\"" in forced_catch
    assert "\"message_timeout_stale_refresh\"" in forced_catch
    assert "refreshContentScriptAndNudge(base, tab, platform, \"forced_cycle_message_timeout\"" in forced_catch
    assert "refresh_attempted: true" in forced_catch
    assert "refreshContentScriptAndNudge(base, t, platform, \"ensure_loop_message_timeout\"" in ensure_catch
    assert "refreshTabForMissingContentScript" not in ensure_catch
    assert "content_script_manifest_refresh_scheduled" in background


def test_extension_auto_reload_is_immediate_with_alarm_backup():
    background = _read("extension/background.js")

    assert 'const EXTENSION_AUTO_RELOAD_ALARM = "uc-extension-auto-reload"' in background
    assert "const EXTENSION_AUTO_RELOAD_DEBOUNCE_MS = 30 * 1000" in background
    assert "const EXTENSION_AUTO_RELOAD_MAX_ATTEMPTS = 8" in background
    assert "chrome.alarms.create(EXTENSION_AUTO_RELOAD_ALARM" in background
    schedule_block = background.split('"extension_auto_reload_scheduled"', 1)[1].split(
        "return true;",
        1,
    )[0]
    assert "chrome.runtime.reload()" in schedule_block
    assert "setTimeout(() =>" not in schedule_block
    alarm_block = background.split("chrome.alarms.onAlarm.addListener", 1)[1].split(
        "else if (a.name === ALARM)",
        1,
    )[0]
    assert "a.name === EXTENSION_AUTO_RELOAD_ALARM" in alarm_block
    assert "chrome.runtime.reload()" in alarm_block


def test_recoverable_page_shells_recover_without_waiting_on_x_native_retry():
    content = _read("extension/content.js")

    assert "function recoverablePageActionIsSafe" in content
    assert "function findRecoverablePageActionButton" in content
    assert "async function attemptRecoverablePageInteraction" in content
    assert "await attemptRecoverablePageInteraction(p.id, shell)" in content
    assert "https://x.com/explore" in content
    assert "uc_x_shell_global_step" in content
    assert "https://x.com/i/flow/login?redirect_after_login=%2Fhome" not in content
    assert "https://x.com/home?uc_recover=" in content
    recover_block = content.split("async function attemptRecoverablePageInteraction", 1)[1].split(
        "// Capture is ALWAYS ON", 1
    )[0]
    safety_block = content.split("function recoverablePageActionIsSafe", 1)[1].split(
        "function findRecoverablePageActionButton", 1
    )[0]
    find_button_block = content.split("function findRecoverablePageActionButton", 1)[1].split(
        "function switchXHostForRecoverableShell", 1
    )[0]
    assert 'platformId !== "x"' in safety_block
    assert 'el.matches("a[href]")' in safety_block
    assert 'el.closest && el.closest("form") || el.form' in safety_block
    assert "recoverablePageActionIsSafe(platformId, el)" in find_button_block
    assert "platformId === \"x\"" in recover_block
    assert "Date.now() - last < 15000" in recover_block
    x_click_block = recover_block.split('if (platformId === "x") {', 1)[1].split(
        "if (last && Date.now() - last < 60000)", 1
    )[0]
    assert "button.click()" not in x_click_block
    assert "switchXHostForRecoverableShell(shell)" in recover_block

    x_recovery = recover_block.split('if (platformId === "x")', 1)[1].split(
        'if (last && Date.now() - last < 60000)', 1,
    )[0]
    assert "switchXHostForRecoverableShell(shell)" in x_recovery
    assert "button.click()" not in x_recovery

    x_retry_shell = recover_block.split(
        'if (platformId === "x" && shell.reason === "try_again_empty_state")',
        1,
    )[1].split("const key = `uc_recover_click_", 1)[0]
    assert "switchXHostForRecoverableShell(shell)" in x_retry_shell
    assert "button2.click()" not in x_retry_shell


def test_tiktok_zero_progress_reports_probe_and_page_recovery():
    content = _read("extension/content.js")
    tiktok_block = content.split("const tiktok = {", 1)[1].split(
        "// ===========================================================================\n// Lemon8",
        1,
    )[0]

    assert "function tiktokBumpZeroProgress()" in content
    assert "async function tiktokReportPageHealth" in content
    assert 'probe_reason: "no_dom_media_candidates"' in tiktok_block
    assert '"recoverable_error_shell"' in tiktok_block
    assert '"tiktok_blank_page"' in tiktok_block
    assert '"tiktok_zero_progress"' in tiktok_block
    assert "record_empty: true" in tiktok_block


def test_tiktok_forced_recovery_uses_short_scroll_pass():
    content = _read("extension/content.js")
    tiktok_block = content.split("const tiktok = {", 1)[1].split(
        "// ===========================================================================\n// Lemon8",
        1,
    )[0]

    assert 'const forcedRecovery = forcedRecoveryMode("tiktok")' in tiktok_block
    assert "autoScroll(forcedRecovery ? 3 : 10" in tiktok_block
    assert "maxPauseMs: forcedRecovery ? 1500 : 3500" in tiktok_block


def test_tiktok_browser_upload_allows_webapp_prime_cdn_not_regular_pages():
    background = _read("extension/background.js")
    allow_block = background.split("function tiktokBrowserUploadHostAllowed", 1)[1].split(
        "function shouldBrowserUploadMedia",
        1,
    )[0]

    cases = {"v16-webapp-prime.tiktok.com": True, "v19-webapp.tiktok.com": True,
             "v16.tiktokcdn.com": True, "sf16-website-login.neutral.ttwstatic.com": True,
             "ttwstatic.com": False, "www.tiktok.com": False, "tiktok.com": False,
             "www.tiktok.com.evil.invalid": False, "v16-webapp-prime.tiktok.com.evil.invalid": False}
    script = """const vm = require('node:vm');
const [body, cases] = JSON.parse(process.argv[1]);
const results = Object.fromEntries(Object.keys(cases).map(host =>
  [host, vm.runInNewContext('(function tiktokBrowserUploadHostAllowed' + body + ')(host)', {host}, {timeout: 100})]));
process.stdout.write(JSON.stringify(results));"""
    result = subprocess.run(["node", "-e", script, json.dumps([allow_block, cases])],
                            capture_output=True, text=True, check=True, timeout=10)
    assert json.loads(result.stdout) == cases
    assert "if (platform === \"tiktok\") return tiktokBrowserUploadHostAllowed(host);" in background
    assert "www.tiktok.com" not in allow_block


def test_tiktok_browser_upload_is_async_for_normal_cycles():
    background = _read("extension/background.js")
    ingest_block = background.split('case "ingest": {', 1)[1].split(
        'case "discover": {',
        1,
    )[0]

    assert 'platform === "tiktok" && uploadCandidateCount > 0' in ingest_block
    assert "!hasActiveBrowserMediaRevisit(allItems)" in ingest_block
    assert "browser_upload_candidates_queued" in ingest_block
    assert "async: true" in ingest_block


def test_facebook_scrape_pass_is_bounded_but_not_reload_happy():
    content = _read("extension/content.js")

    one_shot_block = content.split("const ONE_SHOT_TIMEOUT_MS_BY_PLATFORM = {", 1)[1].split(
        "};", 1
    )[0]
    loop_block = content.split("const LOOP_CYCLE_TIMEOUT_MS_BY_PLATFORM = {", 1)[1].split(
        "};", 1
    )[0]
    facebook_block = content.split("const facebook = {", 1)[1].split(
        "const strava = {", 1
    )[0]

    assert re.search(r"facebook:\s*5\s*\*\s*60\s*\*\s*1000", one_shot_block)
    assert re.search(r"facebook:\s*7\s*\*\s*60\s*\*\s*1000", loop_block)
    assert "autoScroll(forcedRecovery ? 4 : 7" in facebook_block


def test_background_forced_recovery_waits_longer_than_content_one_shot():
    background = _read("extension/background.js")
    content = _read("extension/content.js")

    reload_block = background.split("const FORCED_CYCLE_HARD_RELOAD_MS_BY_PLATFORM = {", 1)[1].split(
        "};", 1
    )[0]
    one_shot_block = content.split("const ONE_SHOT_TIMEOUT_MS_BY_PLATFORM = {", 1)[1].split(
        "};", 1
    )[0]
    fallback = re.search(
        r"return\s+FORCED_CYCLE_HARD_RELOAD_MS_BY_PLATFORM\[platformId\]\s*\|\|\s*(\d+)\s*\*\s*60\s*\*\s*1000",
        background,
    )
    assert fallback

    def minutes(block: str, platform: str, default: int | None = None) -> int:
        match = re.search(rf"{platform}:\s*(\d+)\s*\*\s*60\s*\*\s*1000", block)
        if match:
            return int(match.group(1))
        assert default is not None
        return default

    hard_reload_fallback_min = int(fallback.group(1))
    for platform in ("instagram", "strava", "tiktok", "lemon8", "threads", "x", "facebook"):
        assert minutes(reload_block, platform, hard_reload_fallback_min) > minutes(one_shot_block, platform)


def test_x_page_recovery_limit_cools_then_retries():
    background = _read("extension/background.js")

    assert "const PAGE_RECOVERY_LIMIT_COOLDOWN_MS_BY_PLATFORM = {" in background
    assert "x: 10 * 60 * 1000" in background
    assert "limitUntil" in background
    assert "attempt_limit_cooling" in background


def test_x_scraper_accepts_modern_timeline_cells():
    content = _read("extension/content.js")
    harvest_block = content.split("function harvestXPosts", 1)[1].split(
        "// Click a named home-timeline tab",
        1,
    )[0]
    x_block = content.split("const x = {", 1)[1].split(
        "const threads = {",
        1,
    )[0]

    assert "function xStatusHref" in content
    assert "function xTweetRoots" in content
    assert 'div[data-testid="cellInnerDiv"]' in content
    assert "xTweetRoots().forEach((art)" in harvest_block
    assert "xTweetRoots().forEach((art)" in x_block


def test_intimate_network_filters_are_applied_before_content_is_emitted():
    content = _read("extension/content.js")
    source = _content_source()

    assert "const INTIMATE_MAX_POST_LIKES = 500;" in content
    assert "const INTIMATE_MAX_PROFILE_FOLLOWERS = 2500;" in content
    assert "user.is_business_account !== true && user.is_professional_account !== true" in content
    assert "meta.likes_count > INTIMATE_MAX_POST_LIKES" in content
    assert "facebook_non_person_skipped" in content
    assert "threadsVerifiedBadge(box)" in content
    assert "xPostExceedsEngagementLimit" in content
    assert "hasVisibleTikTokMerchantTag" in content
    assert "skip Lemon8 profile" in content
    assert 'igFamousFollowerCap() { return lsBoundedInt("ucIgFamousFollowerCap", 2500, 500, 2500); }' in source


def test_x_threads_following_feed_is_default_and_for_you_is_opt_in():
    content = _read("extension/content.js")
    x_block = content.split("const x = {", 1)[1].split(
        "const threads = {",
        1,
    )[0]
    threads_block = content.split("const threads = {", 1)[1].split(
        "function facebookHandleFromHref",
        1,
    )[0]

    assert "function allowForYouFeedPass" in content
    assert 'lsGet("uc_allow_for_you_feed", "0") === "1"' in content
    assert 'allowForYouFeedPass("x") && cycle % 4 === 0' in x_block
    assert re.search(r'else feed = \(?await xSelectTab\("Following"\)\)? \? "home/following" : "home";', x_block)
    assert 'allowForYouFeedPass("threads") && c % 4 === 0' in threads_block
    assert re.search(r'await threadsSelectFeed\("Following"\)\)? \? "following" : "feed"', threads_block)


def test_x_threads_hard_recovery_returns_to_home_feed():
    background = _read("extension/background.js")
    ingest = _read("src/bridges/browser_ingest")
    hard_refresh_block = background.split("async function hardRefreshForcedCycleTab", 1)[1].split(
        "async function refreshTabForMissingContentScript",
        1,
    )[0]

    assert 'const HOME_NAV_HARD_REFRESH_PLATFORMS = new Set([' in background
    # x + threads are the original hard-recovery targets; lemon8 was added later
    # (c313fad — canonical /topic/food?region=sg) — the test just requires both
    # legacy platforms remain in the set.
    _hr_line = [line for line in background.splitlines() if "const HOME_NAV_HARD_REFRESH_PLATFORMS" in line][0]
    assert '"x"' in _hr_line and '"threads"' in _hr_line
    assert "function hardRefreshNavigationUrl" in background
    assert "https://x.com/home" in background
    assert "https://twitter.com/home" not in hard_refresh_block
    assert "uc_recover=" in background
    assert "recovery_nav" in hard_refresh_block
    assert '"recovery_nav": body.get("recovery_nav")' in ingest
    assert '"recovery_target_url": body.get("recovery_target_url")' in ingest
    assert "chrome.tabs.update(tab.id, { url: targetUrl })" in hard_refresh_block
    assert "chrome.tabs.reload(tab.id, { bypassCache: true })" in hard_refresh_block


def test_scraper_refresh_and_loop_nudges_close_canonical_duplicate_tabs():
    background = _read("extension/background.js")
    refresh_block = background.split("async function refreshScraperTabs", 1)[1].split(
        "async function fetchTabMemoryMetrics",
        1,
    )[0]
    loop_block = background.split("async function ensureLoops", 1)[1].split(
        "const lastKick = {};",
        1,
    )[0]

    assert "const duplicateRows = []" in background
    assert "duplicateRows.push(cur)" in background
    assert "duplicateRows.push(row)" in background
    assert "async function closeDuplicateScraperTabRows" in background
    assert "await chrome.tabs.remove(id)" in background
    assert "function isExtensionControlTabUrl" in background
    assert 'u.protocol === "chrome-extension:" && u.pathname === "/tabs.html"' in background
    assert "async function closeDuplicateExtensionControlTabs" in background
    assert "isBlankStartupTab" in background
    assert "closeDuplicateExtensionControlTabs(`refresh:${reason}`)" in refresh_block
    assert "setScraperTabPinnedState(t, pinScraperTabs)" in refresh_block
    assert "pinStateChanged" in refresh_block
    assert "...selection.rows.filter((row) => !activeIds.has(row.platform.id))" in refresh_block
    assert "closedDuplicates: closed.closed" in refresh_block
    assert "closeDuplicateScraperTabRows(selection.duplicateRows, `ensure_loops:${reason || \"nudge\"}`)" in loop_block
    tab_lookup = background.split("async function tabForPlatform", 1)[1].split("async function isLoggedIn", 1)[0]
    assert "selectCanonicalScraperTabRows(tabs)" in tab_lookup
    assert "closeDuplicateScraperTabRows(selection.duplicateRows" in tab_lookup


def test_auto_opened_scraper_tabs_are_unpinned_by_default():
    background = _read("extension/background.js")
    ensure_block = background.split("async function ensureScraperTabsOpen", 1)[1].split(
        "async function refreshScraperTabs",
        1,
    )[0]

    assert 'const SCRAPER_TABS_PINNED_KEY = "ucPinScraperTabs"' in background
    assert "async function scraperTabsPinned()" in background
    assert "return stored && stored[SCRAPER_TABS_PINNED_KEY] === true" in background
    assert "const pinScraperTabs = await scraperTabsPinned();" in ensure_block
    assert "closeDuplicateExtensionControlTabs(`ensure:${reason || \"tabs\"}`)" in ensure_block
    assert "pinned: pinScraperTabs" in ensure_block
    assert "pinned: true" not in ensure_block


def test_extension_exposes_tab_budget_assertion():
    background = _read("extension/background.js")
    assert "async function browserTabBudgetSnapshot()" in background
    assert "pinned_scraper_tabs_without_opt_in" in background
    assert "scraper_tab_budget_exceeded" in background
    assert 'case "tabBudget"' in background
    assert 'assertBrowserTabBudget(`ensure:${reason || "tabs"}`)' in background
    assert "assertBrowserTabBudget(`refresh:${reason}`)" in background


def test_browser_upload_attempt_limits_prioritize_video_platforms():
    background = _read("extension/background.js")
    limits_block = background.split("const BROWSER_UPLOAD_ATTEMPT_LIMIT_BY_PLATFORM = {", 1)[1].split(
        "};",
        1,
    )[0]

    assert re.search(r"instagram:\s*4", limits_block)
    assert re.search(r"threads:\s*3", limits_block)
    assert re.search(r"tiktok:\s*2", limits_block)
    # Facebook raised 2 -> 6: FB feed photos are now routed through the
    # browser-upload transport (session-bound fbcdn URLs fail a server-side
    # fetch), and a 2/cycle cap throttled photo-heavy feeds.
    assert re.search(r"facebook:\s*6", limits_block)
    assert re.search(r"x:\s*1", limits_block)


def test_dom_video_harvest_uses_all_video_source_urls():
    content = _read("extension/content.js")
    helper_block = content.split("function videoUrlsFromElement", 1)[1].split(
        "function elementLooksTooSmall",
        1,
    )[0]
    tiktok_block = content.split("const tiktok = {", 1)[1].split(
        "function parsePostIdFromUrl",
        1,
    )[0]
    dom_block = content.split("function harvestDom", 1)[1].split(
        "const threads = {",
        1,
    )[0]
    post_url_block = content.split("function domPostUrlForElement", 1)[1].split(
        "function harvestDom",
        1,
    )[0]

    assert "add(video.currentSrc)" in helper_block
    assert "add(video.src)" in helper_block
    assert 'video.querySelectorAll("source[src]")' in helper_block
    assert 'video.querySelectorAll("source[srcset]")' in helper_block
    assert "videoUrlsFromElement(v).forEach((u, sourceIndex)" in tiktok_block
    assert '"dom_video_" + urlId(u) + "_" + sourceIndex' in tiktok_block
    assert "videoUrlsFromElement(v).forEach((u)" in dom_block
    assert 'platform === "instagram"' in post_url_block
    assert "location.pathname || \"\"" in post_url_block
    assert "new URL(location.pathname, location.origin).href" in post_url_block


def test_instagram_browser_media_detail_revisit_is_enabled():
    content = _read("extension/content.js")
    revisit_block = content.split("function browserMediaRevisitUrlOk", 1)[1].split(
        "async function maybeStartBrowserMediaRevisit",
        1,
    )[0]

    assert 'new Set(["instagram", "x", "threads", "facebook", "lemon8"])' in content
    assert 'platform === "instagram"' in revisit_block
    assert re.search(r"\?:p\|reel\|reels\|tv\|stories", revisit_block)
    instagram_block = content.split("const instagram = {", 1)[1].split(
        "const tiktok = {",
        1,
    )[0]
    assert 'maybeStartBrowserMediaRevisit("instagram", igOwner, { allowNew: !igYieldTurn })' in instagram_block
    assert "mediaRevisit && mediaRevisit.navigating" in instagram_block
    assert "finishInstagramBrowserMediaRevisit(mediaRevisit, igOwner)" in instagram_block
    helper_block = content.split("async function finishInstagramBrowserMediaRevisit", 1)[1].split(
        "function collectIgDetailDomMedia",
        1,
    )[0]
    assert "collectIgDetailDomMedia" in helper_block
    assert 'markBrowserMediaRevisitItems("instagram", detailSink, activeMediaRevisit)' in helper_block
    assert re.search(r'finishBrowserMediaRevisit\(\s*"instagram",', helper_block)


def test_browser_revisit_checks_instagram_budget_before_claim_and_uses_page_url_only():
    content = _read("extension/content.js")
    revisit_block = content.split("async function maybeStartBrowserMediaRevisit", 1)[1].split(
        "async function finishBrowserMediaRevisit", 1
    )[0]
    assert revisit_block.index("_igRevisitBudgetHooks?.has &&") < revisit_block.index("getBrowserMediaRevisitTarget")
    assert re.search(r"has:\s*hasInstagramRevisitBudget", content)
    assert "const url = target.post_url;" in revisit_block
    assert "target.post_url || target.source_url" not in revisit_block
    assert "const tabId = await browserRevisitTabId()" in revisit_block
    assert "active.tab_id" in revisit_block
    assert "tab_id: tabId" in revisit_block
    assert "detail_navigation_timeout" in revisit_block
    assert "result_pending" in revisit_block


def test_browser_revisit_storage_failure_defers_without_aborting_the_scrape_cycle():
    content = _read("extension/content.js")
    revisit_block = content.split("function browserMediaRevisitKey", 1)[1].split(
        "const tiktok =", 1,
    )[0]

    assert "browser_storage_unavailable" in revisit_block
    assert "chrome.storage.local" in revisit_block
    assert "if (!await saveBrowserMediaRevisitState(platform, state))" in revisit_block
    assert "localStorage.setItem(browserMediaRevisitKey(platform)" not in revisit_block


def test_browser_revisit_owner_recovers_closed_or_stalled_tab():
    content = _read("extension/content.js")
    background = _read("extension/background.js")
    assert 'type: "getBrowserRevisitTabState"' in content
    assert "owner_heartbeat_at" in content
    assert "detail_tab_closed" in content
    assert "detail_tab_owner_unresponsive" in content
    assert "detail_result_timeout" in content
    assert 'msg.type === "getBrowserRevisitTabState"' in background
    assert "chrome.tabs.get(tabId" in background


def test_browser_revisit_background_watchdog_releases_abandoned_navigation():
    background = _read("extension/background.js")
    assert "BROWSER_REVISIT_WATCHDOG_PREFIX" in background
    assert "browserRevisitNavigationStarted" in background
    assert "detail_navigation_timeout" in background
    assert "detail_result_timeout" in background
    assert "runBrowserRevisitWatchdog(a.name)" in background


def test_instagram_tuning_knobs_are_bounded_and_explicit():
    content = _read("extension/content.js")
    assert 'lsBoundedInt("ucIgStorySweepCap", 6, 5, 8)' in content
    assert 'lsBoundedInt("ucIgDeepProfileCap", 3, 2, 5)' in content
    assert 'lsBoundedInt("ucIgRestWindowMinutes", 10, 8, 22)' in content
    assert 'lsBoundedInt("ucIgFamousFollowerCap", 2500, 500, 2500)' in content
    assert 'lsBoundedInt("ucIgRevisitHourlyCap", 11, 0, 11)' in content
    assert 'lsBoundedInt("ucIg429CooldownMinutes", DEFAULT_THROTTLE_BACKOFF_MINS.instagram, 45, 180)' in content
    assert "consumeInstagramRevisitBudget()" in content
    assert "pool.slice(0, igStorySweepCap())" in content
    assert "slice(0, igTargetBudget())" in content


def test_post_reload_scrape_nudge_waits_and_retries_for_heavy_tabs():
    background = _read("extension/background.js")

    delay_block = background.split("const POST_RELOAD_NUDGE_DELAY_MS_BY_PLATFORM = {", 1)[1].split(
        "};", 1
    )[0]
    retry_block = background.split("const POST_RELOAD_NUDGE_RETRY_DELAY_MS_BY_PLATFORM = {", 1)[1].split(
        "};", 1
    )[0]

    assert re.search(r"tiktok:\s*75000", delay_block)
    assert re.search(r"threads:\s*45000", delay_block)
    assert re.search(r"x:\s*75000", delay_block)
    assert re.search(r"threads:\s*60000", retry_block)
    assert re.search(r"tiktok:\s*90000", retry_block)
    assert re.search(r"x:\s*90000", retry_block)
    assert "post_reload_scrape_nudge_retry_scheduled" in background
    assert "post_reload_retry: true" in background
    assert "post_reload_timeout_manifest_refresh" in background
    assert "forced_cycle_reload_debounced_refresh" in background


def test_facebook_has_post_text_fallback_when_permalink_ids_are_missing():
    content = _read("extension/content.js")
    facebook_block = content.split("function harvestFacebookPosts(entity)", 1)[1].split(
        "// Facebook", 1
    )[0]

    assert "function facebookPostIdFromHref" in content
    assert "function facebookAuthorFromArticle" in content
    assert "url.searchParams.get(\"id\")" in content
    assert "/^\\/people\\//i.test(path)" in content
    assert "fbdom_" in facebook_block
    assert 'metadata: {' in facebook_block
    assert 'source: linkId ? "facebook_dom_article" : "facebook_dom_article_fallback"' in facebook_block
    assert "const posts = harvestFacebookPosts(entity)" in content


def test_facebook_reports_content_progress_and_zero_progress():
    content = _read("extension/content.js")
    facebook_block = content.split("const facebook = {", 1)[1].split(
        "const STRAVA_ROUTE_NAV_MIN_MS", 1
    )[0]

    assert "function facebookReportPageHealth" in content
    assert "facebook_content_progress" in facebook_block
    assert "facebook_content_zero_progress" in facebook_block
    assert "zero_progress_streak" in facebook_block
    assert "media_candidates" in facebook_block
    assert 'scheduleOneShotReload(this, "zero content")' in facebook_block


def test_stalled_scrape_passes_are_force_cleared_on_timeout():
    content = _read("extension/content.js")
    timeout_table = content.split("const TIMEOUT_RELOAD_STREAK_BY_PLATFORM = {", 1)[1].split("};", 1)[0]

    assert "function forceClearScrapePass()" in content
    assert 'const PAGE_RECOVERY_ENABLED = new Set(["facebook", "instagram", "lemon8", "tiktok", "threads", "x"])' in content
    assert "log\\s*in\\s+to\\s+facebook" in content
    assert "log\\s*in\\s+to\\s+instagram" in content
    assert "feed_empty_state" in content
    assert "forceClearScrapePass();" in content
    assert "scrape_pass_forced_clear: true" in content
    assert re.search(r"tiktok:\s*1", timeout_table)
    assert re.search(r"threads:\s*1", timeout_table)
    assert re.search(r"x:\s*1", timeout_table)
    assert re.search(r"facebook:\s*1", timeout_table)


def test_direct_fallback_fetches_are_bounded():
    content = _read("extension/content.js")

    direct_block = content.split("async function directSendFallback", 1)[1].split(
        "async function send(", 1
    )[0]

    assert "const DEFAULT_DIRECT_SEND_TIMEOUT_MS = 20000" in content
    assert "const DIRECT_SEND_TIMEOUT_MS_BY_TYPE" in content
    assert "function directSendTimeoutMs(msg)" in content
    assert "UCDirectSendTimeout" in direct_block
    assert "withDeadline(" in direct_block
    assert "fetch(DIRECT_INGEST_BASE + request.path" in direct_block


def test_browser_recovery_optional_writes_are_nonblocking():
    content = _read("extension/content.js")
    lemon8_block = content.split("const lemon8 = {", 1)[1].split(
        "// ===========================================================================\n// Twitter / X",
        1,
    )[0]
    x_block = content.split("const x = {", 1)[1].split("function harvestFacebookPosts", 1)[0]
    facebook_block = content.split("const facebook = {", 1)[1].split(
        "const STRAVA_ROUTE_NAV_MIN_MS", 1
    )[0]

    assert "function sendSideEffect" in content
    assert "Lemon8 author write" in lemon8_block
    assert "Lemon8 ${entity} forced media write" in lemon8_block
    assert "X seen-user write" in x_block
    assert "Facebook seen-user write" in facebook_block
    assert re.search(r"forcedRecovery\s*\?\s*\(sendSideEffect\(", lemon8_block)
    assert "await send(ingestPayload, { timeoutMs: 45000 })" in lemon8_block
    assert "sendSideEffect(usersPayload, \"lemon8\"" in lemon8_block
    assert 'send({ type: "posts", platform: "x"' not in x_block
    assert 'await send({ type: "posts", platform: "facebook"' not in facebook_block
    assert "if (activeMediaRevisit && !forcedRecovery)" in x_block
    assert "`X ${entity} media write`" in x_block
    assert "{ timeoutMs: forcedRecovery ? 12000 : 25000 }" in x_block
    assert "await send(ingestPayload, { timeoutMs: 45000 })" in x_block
    assert "{ timeoutMs: forcedRecovery ? 30000 : 45000 }" in facebook_block


def test_forced_recovery_probe_does_not_block_scrape_cycle():
    content = _read("extension/content.js")
    probe_block = content.split("async function reportBrowserRecoveryProbe", 1)[1].split(
        "function browserMediaRevisitUrlOk", 1
    )[0]

    assert "probe_reason: \"forced_recovery_started\"" in probe_block
    assert "send({" in probe_block
    assert "return send({" not in probe_block
    assert "await send({" not in probe_block
    assert "{ timeoutMs: 8000 }" in probe_block
    assert "return null;" in probe_block


def test_x_error_shell_uses_x_only_recovery_with_longer_backoff():
    content = _read("extension/content.js")
    recover_block = content.split("async function attemptRecoverablePageInteraction", 1)[1].split(
        "// Capture is ALWAYS ON", 1
    )[0]
    switch_block = content.split("function switchXHostForRecoverableShell", 1)[1].split(
        "async function attemptRecoverablePageInteraction", 1
    )[0]

    assert "function switchXHostForRecoverableShell" in content
    assert "uc_x_shell_nav_" in switch_block
    assert "https://twitter.com/home?uc_recover=" not in switch_block
    assert "https://x.com/home?uc_recover=" in switch_block
    assert "https://x.com/explore?uc_recover=" in switch_block
    assert "5 * 60000" in switch_block
    assert "navigating to ${target}" in switch_block
    assert "uc_x_shell_global_step" in switch_block
    assert "https://x.com/i/flow/login?redirect_after_login=%2Fhome" not in switch_block
    assert "failed_script" in switch_block
    assert "uc_recover_click_x_failed_script_url" in recover_block
    assert '"https://x.com/home?uc_recover="' in recover_block
    assert "Date.now() - last < 15000" in recover_block




def test_memory_sensitive_tabs_get_scheduled_soft_reload():
    background = _read("extension/background.js")

    assert 'const ALARM_MEMORY = "uc-memory-check"' in background
    assert 'const MEMORY_SENSITIVE_PLATFORMS = new Set(["facebook", "threads"])' in background
    assert re.search(r"const MEMORY_CHECK_INTERVAL_MIN\s*=\s*30\s*;", background)
    assert re.search(r"const MEMORY_RELOAD_THRESHOLD_JS_MB\s*=\s*250\s*;", background)
    assert re.search(r"const MEMORY_RELOAD_DOM_NODES\s*=\s*40000\s*;", background)
    assert re.search(r"const MEMORY_RELOAD_MIN_INTERVAL_MIN\s*=\s*90\s*;", background)
    assert re.search(r"const MEMORY_TIME_CAP_MIN\s*=\s*240\s*;", background)
    assert "async function checkMemorySensitiveTabs" in background
    assert "async function fetchTabMemoryMetrics" in background
    assert "async function memoryReloadThresholdMB" in background
    # Alarm is created alongside the other periodic alarms.
    assert "chrome.alarms.create(ALARM_MEMORY" in background
    # Dispatcher branch runs the check when the alarm fires.
    alarm_block = background.split("chrome.alarms.onAlarm.addListener", 1)[1].split(
        "// scraper hosts that have a content-script scraper",
        1,
    )[0]
    assert "a.name === ALARM_MEMORY" in alarm_block
    assert "checkMemorySensitiveTabs(" in alarm_block
    # Reload uses tabs.reload (preserves tab group + pinned state).
    check_block = background.split("async function checkMemorySensitiveTabs", 1)[1].split(
        "async function scheduleAlarm",
        1,
    )[0]
    assert "chrome.tabs.reload(tab.id, { bypassCache: false })" in check_block
    # Post-reload nudge reuses the existing scheduler primitive.
    assert "schedulePostReloadScrapeNudge(base, tab, platform, `memory_soft_reload_${triggerReason}`" in check_block
    # Debounce shares state with the forced-cycle path so we never double-reload.
    assert "lastForcedReloadByTab[String(tab.id)]" in check_block
    # Testing override key so a low threshold can force a reload during verification.
    assert 'const MEMORY_THRESHOLD_MB_OVERRIDE_KEY = "memoryReloadThresholdMB"' in background
    # Observability lands in browser_ingest_events via recordServiceWorkerRecovery.
    assert '"memory_soft_reload"' in check_block
    assert '"memory_reload_debounced"' in check_block
    assert '"memory_check_skipped"' in check_block
    # Metrics fields propagated in the extras.
    assert "memory_js_heap_mb" in check_block
    assert "memory_dom_nodes" in check_block
    # Popup counter is incremented via ucStatus.
    assert "memoryReloadCount" in check_block




def test_extension_bundle_sizes_stay_within_growth_budget():
    """Fail if content.js or background.js grows > 10% vs the recorded baseline.

    Guards against accidental dependency bloat — e.g. an errant import from a
    shared module dragging in tens of kilobytes of dead code.

    Baseline is the size captured right after step 6 of
    docs/plans/extension-bundler.md landed (final rebuild before shared/
    extraction began). Budget = baseline * 1.10.

    If a legitimate feature crosses the budget, bump `_BUNDLE_SIZE_BASELINE_BYTES`
    in this file in the SAME commit that grows the bundle, and note the
    justification in the commit message. Do NOT silently bump.
    """
    for name, baseline in _BUNDLE_SIZE_BASELINE_BYTES.items():
        path = ROOT / "extension" / "dist" / name
        assert path.is_file(), f"missing bundle: {path}"
        actual = path.stat().st_size
        budget = int(baseline * _BUNDLE_SIZE_BUDGET_MULTIPLIER)
        assert actual <= budget, (
            f"{name} bundle is {actual} B, exceeds budget {budget} B "
            f"(baseline {baseline} B, budget = baseline x "
            f"{_BUNDLE_SIZE_BUDGET_MULTIPLIER}). Investigate what dependency "
            f"was added; do NOT commit the growth as a new baseline without "
            f"documenting the justification."
        )


def test_content_script_includes_silent_zero_yield_detection():
    """Assert that the compiled bundle includes silent zero yield detection logic."""
    content = _read("extension/content.js")
    assert "SILENT_ZERO_STREAK" in content
    assert "isPopulatedFeed" in content
    assert "browser_content_silent_zero" in content


def test_main_world_blob_relay_and_platform_fixes_bundled():
    content = _read("extension/content.js")
    background = _read("extension/background.js")
    inject = _read("extension/inject.js")

    assert "fetchBlobInMainWorld" in content
    assert "blob_fetch_result" in content
    assert "fetchBlobViaMainWorld" in background
    assert "prioritizeBrowserUploadCandidates" in background
    assert "main_world_blob_multipart" in background
    assert "progressive_urls" in inject
    assert "ures.core.screen_name" in inject
    assert "fetch_blob" in inject
    assert "silent_zero_candidates" in content


def _run_social_comments(fn: str, arg) -> object:
    """Import the pure TS module with Node's built-in type stripping."""
    module = (ROOT / "extension/src/shared/social_comments.ts").as_uri()
    script = (
        "const [mod, fn, arg] = JSON.parse(process.argv[1]);"
        "import(mod).then((m) => process.stdout.write(JSON.stringify(m[fn](arg))));"
    )
    result = subprocess.run(
        ["node", "--no-warnings", "-e", script, json.dumps([module, fn, arg])],
        capture_output=True, text=True, check=True, timeout=20,
    )
    return json.loads(result.stdout)


def test_instagram_post_page_comments_parse_live_relay_shape():
    """IG /p/ pages server-render comments under comments_media (2026-12-05);
    the deep pass that fetched comments is starved by detail revisits, so
    instagram_comments died 2026-09-02. Post id must match instagram_posts'
    "<media_pk>_<owner_pk>" key so comments link to their post."""
    node = {
        "pk": "18000000000000001", "id": "18000000000000001", "text": "so good",
        "created_at": 1796000000, "comment_like_count": 3, "parent_comment_id": None,
        "user": {"pk": "111", "id": "111", "username": "friend", "is_verified": False},
    }
    verified = {**node, "pk": "18000000000000002", "id": "18000000000000002",
                "user": {"pk": "222", "username": "celeb", "is_verified": True}}
    blob = {"require": [["x", "y", None, [{"__bbox": {"result": {"data": {"comments_media": {
        "id": "POLARIS_3890227435745144360", "user": {"id": "75047125914"},
        "comments_connection": {"edges": [{"node": node}, {"node": verified}]},
    }}}}}]]]}
    out = _run_social_comments("igCommentsFromJsonTexts", [json.dumps(blob), "not json", "{}"])
    assert out == [{
        "post_id": "3890227435745144360_75047125914",
        "comments": [{
            "platform_comment_id": "18000000000000001", "author_username": "friend",
            "author_platform_id": "111", "text": "so good", "like_count": 3,
            "created_at": 1796000000, "is_reply": False, "parent_comment_id": None,
        }],
    }]


def test_tiktok_comment_list_api_parse_live_shape():
    """TikTok /api/comment/list/ is snake_case and avatar_thumb is an object;
    verified/enterprise commenters are excluded like everywhere else."""
    data = {"status_code": 0, "comments": [
        {"cid": "761", "text": "nice", "create_time": 1796000000, "digg_count": 4,
         "reply_comment_total": 1, "reply_id": "0",
         "user": {"unique_id": "pal", "nickname": "Pal", "custom_verify": "",
                  "enterprise_verify_reason": "",
                  "avatar_thumb": {"url_list": ["https://p16.tiktokcdn.com/a.jpeg"]}}},
        {"cid": "762", "text": "brand", "user": {"unique_id": "co", "enterprise_verify_reason": "Business"}},
        {"cid": "763", "text": "  "},
    ]}
    assert _run_social_comments("tiktokCommentsFromApi", data) == [{
        "platform_comment_id": "761", "author_username": "pal", "author_nickname": "Pal",
        "author_avatar_url": "https://p16.tiktokcdn.com/a.jpeg", "text": "nice",
        "like_count": 4, "reply_count": 1, "parent_comment_id": None, "created_at": 1796000000,
    }]
    assert _run_social_comments("tiktokCommentsFromApi", {"status_code": 10201, "comments": [data["comments"][0]]}) == []


def test_comment_harvesters_are_wired_into_the_content_bundle():
    content = _read("extension/content.js")
    revisit = content.split("async function finishInstagramBrowserMediaRevisit", 1)[1].split("function collectIgEmbeddedPostMedia", 1)[0]
    assert "await sendInstagramPageComments();" in revisit
    tiktok_cycle = content.split('id: "tiktok",', 1)[1].split("EARLY API EXTRACTION", 1)[0]
    assert "await sendTikTokVideoPageComments(owner);" in tiktok_cycle
    harvester = content.split("async function sendTikTokVideoPageComments", 1)[1].split('id: "tiktok",', 1)[0]
    assert 'wallLeftMs("tiktok", owner) > 0' in harvester
    assert "fetchAndSendTikTokComments(videoId" in harvester
    assert "/api/comment/list/" in content.split("async function fetchAndSendTikTokComments", 1)[1]


def test_tiktok_feed_posts_fetch_their_comments():
    """Most TikTok posts arrive via /following item_list, never a video page,
    so comments gated on /@x/video/ alone stayed near zero (9 rows / 6h vs 68
    posts). Harvested posts with comments now fetch /api/comment/list/ too,
    bounded per cycle, wall-aware, deduped across tab rotation."""
    content = _read("extension/content.js")
    helper = content.split("async function sendTikTokPostComments", 1)[1].split('id: "tiktok",', 1)[0]
    assert "comments_count" in helper
    assert 'wallLeftMs("tiktok", owner) > 0' in helper
    assert "TIKTOK_COMMENTS_MAX_PER_CYCLE" in helper
    assert "tiktokCommentsClaim(videoId)" in helper
    claim = content.split("function tiktokCommentsClaim", 1)[1].split("async function fetchAndSendTikTokComments", 1)[0]
    assert "localStorage" in claim
    fetcher = content.split("async function fetchAndSendTikTokComments", 1)[1].split("async function sendTikTokVideoPageComments", 1)[0]
    assert "/api/comment/list/" in fetcher
    assert "msToken" not in fetcher
    tiktok_cycle = content.split('id: "tiktok",', 1)[1].split("Queue video IDs", 1)[0]
    send_posts = tiktok_cycle.split("TikTok posts to bridge", 1)[1]
    assert "await sendTikTokPostComments(owner, structuredPosts," in send_posts


def test_tiktok_comments_page_cursors_and_fetch_top_replies():
    content = _read("extension/content.js")
    fetcher = content.split("async function fetchAndSendTikTokComments", 1)[1].split("async function sendTikTokVideoPageComments", 1)[0]
    assert "TIKTOK_COMMENT_PAGES_MAX" in content
    assert "has_more" in fetcher
    assert "cursor" in fetcher
    assert "/api/comment/list/reply/" in fetcher
    assert "comment_id=" in fetcher
    assert "parent_comment_id" in fetcher
    assert "reply_count" in fetcher


def test_tiktok_dwell_guard_uses_extension_storage_and_real_author():
    content = _read("extension/content.js")
    assert "uc_tiktok_dwell" in content
    assert "chrome.storage.local" in content
    dwell = content.split("uc_tiktok_dwell", 1)[1].split("const forcedRecovery", 1)[0]
    assert "https://www.tiktok.com/following" in dwell
    assert "${entity}/video/" not in content
    queue = content.split("function tiktokQueueDetailVisit", 1)[1].split("function tiktokPopDetailVisit", 1)[0]
    assert "author" in queue


def test_instagram_tagged_emits_explicit_tagged_in_pairs():
    content = _read("extension/content.js")
    tagged = content.split("async getTagged(", 1)[1].split("async getFollows(", 1)[0]
    assert "tagged_username" in tagged
    assert "tagged_user_id" in tagged
    assert "tagger_username" in tagged
    assert "tagger_user_id" in tagged
    assert "platform_post_id" in tagged
    assert "shortcode" in tagged
    assert "source_url" in tagged
    assert "tagged_in" in tagged
    assert 'kind: "tagged"' in tagged
    assert "/social/ig-tagged-in" in content or "ig-tagged-in" in content
    deep = content.split("async _deep(", 1)[1].split("seedFromSelf(", 1)[0]
    assert "tagged_in" in deep or "ig-tagged-in" in deep


def test_instagram_revisits_yield_the_next_cycle_to_normal_passes():
    """11 revisits/hr at 2 cycles each filled every IG cycle, starving the story
    tray (stories dead 10-16) and deep pass (profiles dead 09-02)."""
    content = _read("extension/content.js")
    starter = content.split("async function maybeStartBrowserMediaRevisit", 1)[1].split("getBrowserMediaRevisitTarget", 1)[0]
    assert "allowNew = true" in starter
    new_claim = starter.rsplit("return active;", 1)[1]
    assert new_claim.index("if (!allowNew) return null;") < new_claim.index("browserRevisitTabId()")
    ig = content.split('const igYieldKey = "uc_ig_revisit_yield";', 1)[1].split("getStoryTray", 1)[0]
    assert '{ allowNew: !igYieldTurn }' in ig
    finish = ig.split("finishInstagramBrowserMediaRevisit(mediaRevisit, igOwner);", 1)[1].split("return {", 1)[0]
    assert "localStorage.setItem(igYieldKey" in finish
    assert "localStorage.removeItem(igYieldKey)" in ig


def test_instagram_uses_graphql_for_dead_rest_endpoints():
    """web_profile_info/feed/user/highlights_tray 404 and reels_media 500 since
    ~2026-10-16; stories, highlights, profiles and posts go through the web
    app's persisted GraphQL queries with REST as fallback."""
    content = _read("extension/content.js")
    for doc_id in ("39989351314045574", "29367295022924226", "40324269663887674", "26970053832668570", "29462508743399625"):
        assert doc_id in content
    assert "https://www.instagram.com/api/graphql" in content
    gql = content.split("async gql(docId", 1)[1].split("async reelsMedia(", 1)[0]
    assert "fetchJson(" not in gql  # graphql replies text/javascript
    assert "JSON.parse(text)" in gql
    tray = content.split("async getStoryTray()", 1)[1].split("async getHighlights(", 1)[0]
    assert "this.reelsMedia(chunk)" in tray
    assert "feed/reels_media/?" not in tray
    profile = content.split("async getProfile(username)", 1)[1].split("async _sendProfile(", 1)[0]
    assert "this._getProfileGql(username)" in profile


def test_facebook_resident_tab_walks_one_person_profile_then_returns():
    content = _read("extension/content.js")
    walk = content.split("async function facebookMaybeWalk", 1)[1].split("function facebookHandleFromLocation", 1)[0]
    assert 'type: "getTargets", platform: "facebook"' in walk
    assert 'location.href = "https://www.facebook.com/";' in walk
    assert "FB_WALK_EVERY" in walk
    fb = content.split("const facebook = {", 1)[1].split("Strava route capture driver", 1)[0]
    assert fb.count("await facebookMaybeWalk(entity, isFeed") == 2
    assert "non-person surface" in fb


def test_facebook_walk_state_survives_page_localstorage_eviction():
    # facebook.com evicts unknown localStorage keys, which reset the walk
    # counter and seen-list; the state must live in extension storage.
    content = _read("extension/content.js")
    walk = content.split("async function facebookMaybeWalk", 1)[1].split("function facebookHandleFromLocation", 1)[0]
    assert 'lsGet("uc_fb_walk' not in walk and 'lsSet("uc_fb_walk' not in walk
    assert 'await fbWalkGet("uc_fb_walk_n"' in walk
    assert 'await fbWalkSet("uc_fb_walk_seen"' in walk
    assert "chrome.storage.local" in content.split("async function fbWalkGet", 1)[1][:200]


def test_facebook_non_person_page_recorded_with_is_person_false():
    content = _read("extension/content.js")
    fb = content.split("const facebook = {", 1)[1].split("Strava route capture driver", 1)[0]
    branch = fb.split("skip non-person Facebook surface", 1)[1].split("return { targets: 1, saved: 0, discovered: 0 };", 1)[0]
    assert "scrapeFacebookProfile(entity, false)" in branch
    assert "non-person profile write" in branch


def test_x_profile_target_page_is_not_preempted_by_new_media_revisit():
    content = _read("extension/content.js")
    x_block = content.split("const x = {", 1)[1].split("const facebook = {", 1)[0] if "const facebook = {" in content.split("const x = {", 1)[1] else content.split("const x = {", 1)[1]
    assert 'maybeStartBrowserMediaRevisit("x", owner, { allowNew: !xOnProfileTarget })' in x_block


def test_instagram_tagged_backfill_sweep_is_bounded_and_tagged_only():
    content = _read("extension/content.js")
    tagged = content.split("async getTagged(userId, username)", 1)[1].split("async getFollows(", 1)[0]
    # Self-pairs (tagger == tagged profile) never emit a relationship.
    assert "String(it.user.pk) === taggedUserId" in tagged
    assert "uc_ig_tagged_backfill_done" in content
    assert "tagged backfill" in content
    backfill = content.split("const pending = pool", 1)[1].split(
        "return { targets: visited, saved, discovered };", 1
    )[0]
    assert 'type: "tagged_in"' in backfill
    assert 'type: "ingest"' not in backfill
    assert ".slice(0, 3)" in backfill


def test_instagram_tagged_posts_use_graphql_first():
    content = _read("extension/content.js")
    tagged = content.split("async getTagged(userId, username)", 1)[1].split("async getFollows(", 1)[0]
    assert tagged.index("PolarisProfileTaggedTabContentQuery") < tagged.index("api/v1/usertags/")
    assert "xdt_api__v1__usertags__user_id__feed_connection" in tagged


def test_x_profile_header_saved_before_try_again_recovery():
    content = _read("extension/content.js")
    branch = content.split('shell.reason === "try_again_empty_state"', 1)[1][:400]
    # Shared infra calls the registered hook; content.ts wires it to the
    # X-section capture function at boot (no shared->platform cycle).
    assert "_xProfileHeaderCaptureHook?.()" in branch
    assert "setXProfileHeaderCaptureHook(() => xCaptureProfileHeaderBeforeRecovery())" in content
    helper = content.split("function xCaptureProfileHeaderBeforeRecovery()", 1)[1].split("function xIsStatusPage", 1)[0]
    assert 'type: "profile", platform: "x"' in helper and "xReportProfileTarget(" in helper


def test_x_queued_profile_visit_is_time_due_before_media_revisit():
    # Media revisits pre-empted the cycle%3 visit, so queued X profiles were
    # never claimed; on the timeline a due visit must run before the revisit.
    content = _read("extension/content.js")
    x_block = content.split("const x = {", 1)[1].split("const facebook = {", 1)[0]
    due = x_block.index("xQueuedProfileDue()")
    revisit = x_block.index('maybeStartBrowserMediaRevisit("x"')
    assert due < revisit
    assert "xMaybeVisitQueuedProfile(owner, cycle, { due: true })" in x_block
    fn = content.split("async function xMaybeVisitQueuedProfile", 1)[1][:900]
    assert "uc_x_last_profile_visit" in fn


def test_x_graphql_author_profiles_are_relayed_as_x_profiles():
    # X throttles profile timelines ("Try again"), but every tweet author in
    # X's GraphQL responses carries the full user legacy block; capture it.
    inject = _read("extension/inject.js")
    assert "function xProfileFrom(" in inject
    assert 'type: "x_profiles"' in inject
    assert 'source: "x_graphql_user"' in inject
    # author user results sit ~14 levels deep in X timeline responses
    assert 'platform === "x" ? 24 : 12' in inject
    fn = inject.split("function xProfileFrom(", 1)[1][:2600]
    assert "platform_user_id: username" in fn
    # current X user shape has no legacy block (counts in relationship_counts)
    assert "o.relationship_counts" in fn and "o.profile_bio" in fn
    content = _read("extension/content.js")
    relay = content.split('m.type === "x_profiles"', 1)[1][:700]
    assert 'type: "profile", platform: "x"' in relay
