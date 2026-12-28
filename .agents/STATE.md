# STAGE DELETE COMPLETE (2026-12-28 19:51+08:00): Bryan's undo done — vault_stage removed, source intact
Per Bryan's "undo" request, deleted ONLY the staged copy `/media/seagatefatblackNACC73PFdata/vault_stage/` (both `unifiedcollector` + `unifiedanalyzer` trees). Verified GONE: `test -d .../vault_stage` → absent; stage drive `/dev/sdd2` now 305G used (was 1.2T) — the ~900G freed was the disposable, never-checksum-proven stage copy. Source vault `/dev/sde2` (label `NADD046Guni`) verified UNTOUCHED: still mounted, all three trees present (`recovery`, `unifiedanalyzer`, `unifiedcollector`), 3.3T used — rsync only ever read it, source was never in any delete args. Other stage-drive contents preserved and unrelated to the migration: `zips/`=234G, `data/`=71G, `backups/`=4.5M.
Method note (for next time): the slow `rm -rf` took 6h and barely progressed because the tree is on **exFAT** with a 162,545-file flat dir (`raw/telegram/2026/11`); switching to `rsync -a --delete` from an empty source cleared it in <1min. On exFAT, prefer rsync-empty-source or per-subtree parallel deletes over `rm -rf`/`find -delete` for huge flat dirs. Markers left in `/var/tmp/unified-vault-stage-*delete-20261228.{log,status}` as audit trail.
Nothing else resumes — Bryan is still reformatting/reworking the plan (see pause note below). If the plan restarts, the stage copy is simply re-created from source by rsync (it was always reproducible).

# VAULT PLAN PAUSED (2026-12-28, owner decision): disk reformat + plan rework — nothing resumes until re-authorized
Bryan paused the whole vault migration to reformat his disks himself and rework the plan later. The resumed stage rsync (wrapper 3578282 / rsync 3578286) was SIGTERM'd and verified gone; that run sent 353,597,869 bytes before termination. Copy progress: Dec20-22 first pass reached 790,066,079,988 of 790,337,109,817 bytes sent for the collector tree, but the copy never completed and no checksum gate ever ran — the stage copy is **incomplete and unproven**, and the analyzer tree copy never started (wrapper was sequential). Stage retained as-is at `/media/seagatefatblackNACC73PFdata/vault_stage`; source untouched/unformatted. `smbd`/`nmbd` left inactive, no containers running. The VAULT RESUME section below is superseded by this pause. Do not resume rsync, run checksum gates, or format anything until Bryan reworks the plan and re-authorizes.

# VAULT RESUME (2026-12-28): owner go-ahead given — Samba stopped, stage rsync resumed
Bryan re-authorized 2026-12-28. Reverified source by UUID `2C30-310F` (now `/dev/sde2`, label `NADD046Guni`) mounted at the vault + bind paths; stage `/dev/sdd2` has 2.5T free. Stopped `smbd`/`nmbd` (3 SMB sessions were connected); `lsof`/`fuser` then showed no vault/stage writers and no containers were running. Resumed the stage copy detached with the original flags (`rsync -rlt --partial`, collector then analyzer): wrapper PID 3578282, rsync PID 3578286 at launch 13:41:22+08:00, log `/var/tmp/unified-vault-stage-resume-20261228.log`, status `/var/tmp/unified-vault-stage-resume-20261228.status`, checkpoint `/var/tmp/unified-vault-checkpoint.md`. Still gated: rsync exit 0 for both trees, then zero-output `rsync -rltcni --delete` checksum dry-runs, then (device re-verified by UUID immediately before) format `mkfs.exfat -L UCVAULT -c 32K`, fstab UUID+`noatime`, restore + repeat checksum, stage retained, services/Samba left stopped. T19 relaunch and analyzer disposable rerun queued after the vault (not concurrent — services stay down).
The BLOCKED-vault paragraph in the ledger below is superseded by this section.

# RESUME LEDGER (2026-12-28): Codex vault/runtime session (01a28d84, Dec19-21) recovered and closed out
Source: codex transcript `~/.codex/sessions/2026/12/19/rollout-…433666.jsonl` (read whole; only user msgs counted) + git/code verification. Collector baseline re-run 2026-12-28: full suite (excl. verify_clean_boot/verify_production) reached 100% with no failures; test_pool_budget+test_readonly_guard re-verified 5 passed exit 0.
DONE (verified pushed): analyzer R1 lossless temporal candidates (4fd8bb0/798f21d), R2 bounded graph upsert (e173730), R3 exact calibration cache proof (90aeaf9), R5 benchmark no-change + tokenizers<1.0 pin (ed7bd1c); analyzer main clean at f571be3. R4 resolver deferred with reason in analyzer STATE. Collector T03-T18 done per tickets board.
T02 CLOSED: post-change 24h pool sampler recovered from exited dashboard container fs (`docker cp`): `SUMMARY samples=288 peak=77 avg=69.0 window=86400s` (<160 budget). Tickets board updated.
BLOCKED vault S2-S5: stage rsync died 2026-12-22 08:50 (host reboot 08:52, SIGTERM) at sent 790,066,079,988 of 790,337,109,817 bytes; stage retained at `/media/seagatefatblackNACC73PFdata/vault_stage`, source untouched/unformatted. Resume blocked: smbd active again holding vault cwd (quiesce gate fails); device now `/dev/sde2` not `/dev/sdf2` (UUID 2C30-310F unchanged) so the exact-device gate as written cannot pass; format = data deletion, blocked here. Unblock: Bryan stops Samba/vault writers, re-authorizes device by UUID, then resume rsync + A3 checksum gate before any format.
BLOCKED T19: 7-day spike daemon + metrics in `/tmp/opencode/t19-spike` lost in Dec22 reboot (~day 6, no verdict data survives). Relaunch needs services/DB up (all exited since reboot) + Bryan go; cannot complete in-session.
BLOCKED (operator, unchanged): WhatsApp QR re-pair; GHunt login; blocked branches recovery/collector-production-recovery + origin/maintenance/collector-db-budget-20260913 (Bryan decision, see branch audit below). Analyzer final full-suite rerun after ed7bd1c never completed (session ended mid-run); post-ed7bd1c analyzer commits are .env.tpl docs only — not re-run, no venv locally; disposable-docker rerun is Bryan's call.
Assumption: Dec19 format authorization does NOT carry over blindly after device rename + reboot + Samba back up; treated as needs fresh go-ahead.

# BRANCH AUDIT (2026-12-27): everything landable is on main, tree clean, 0/0
Merged into main and pushed: dependabot trufflehog 3.100.2 (PR #59), actions/github-script 9.0.0 (PR #58), whatsapp/frontend npm semver+vite (PR #57), and recovery/security-aligned (its only unique change vs its merge-base was two trailing-whitespace lines in base_collector.py). Fixed two pre-existing ruff F401 unused imports on main. Deleted merged branches feat/collector-overhaul, security/security-findings, feat/competitive-upgrade-wave1 (tree-identical to merged PR #46 squash 72bf3671; empty diff proven), all merged dependabot remotes, recovery/security-aligned local+remote and its worktree. Dropped 3 Oct stashes after per-file proof their deltas are in main (extension now 1.23.136; dashboard auth flag landed as 74ac0434; lemon8 queue reset evolved with claim_token; feeder paypal exclusion retired with PayPal).
BLOCKED, left in place for Bryan to decide: recovery/collector-production-recovery (local+remote, Nov-15 dirty-tree snapshot; merge conflicts in 10 files incl. modify/delete on the renamed ig_ingest path, add/add recovery_profiles.py which main already evolved, and it would re-add literal Z:/…json sidecar paths and delete ig_ingest/cookies.py) and origin/maintenance/collector-db-budget-20260913 (Sep-13 branch, PR #30 closed unmerged and superseded by merged PR #31; 32 conflicting files, merging would revert months of main fixes). Final main test counts in the audit report.

# CURRENT CROSS-REPO DRAFT (2026-12-19): vault migration + runtime work
Source of truth: `.agents/tickets/2026-12-19-vault-runtime/spec.md` and
`tickets.md`. Bryan approved Windows-compatible exFAT 32 KiB staging migration
and authorized execution,
preserving only vault `unifiedcollector/` and `unifiedanalyzer/` trees; root
extras may be discarded. Prior dirty worktrees were committed/pushed. S1 passed:
source is `/dev/sdf2`, stage capacity exceeds source allocation, analyzer/face
worker and Samba were stopped, and open-file checks are clean; only analyzer
Postgres remains up. S2 is copying the selected trees to the approved stage.
All vault consumers must remain stopped after restore. Runtime work is offline
only until a separate restart authorization; evidence says a 10x end-to-end
claim is not credible, though temporal/graph phase reductions may be large.

# WHATSAPP BATCH TIMEOUT FIX (2026-12-18): history batches now make progress
Root cause was not media: historical media is deferred instantly by the storage reserve gate. Per-message cost is raw-archive vault writes (measured 1.8-3.3s per ~90KB payload, serialized by Semaphore(1) over 4 consumers) plus DB round trips starved by host load (~34-37 on 6 cores, swap nearly full; Postgres showed client-read waits of seconds). A 99-message batch cannot finish in 120s, and the timeout requeued the whole batch while retries re-archived already-done messages before the dedupe check. Fixes: dedupe before raw archive (duplicates skip all work), WA_CONSUMER_BATCH_TIMEOUT_MAX_SECONDS default 120->600, WhatsApp dedupe TTL default 24h->30d (history sync replays full dumps on reconnect), and timeout/slow logs name session, batch size and stuck message id. Verified live: zero timeouts after restart, whatsapp_messages advanced 02:34:48 -> 04:11:03 UTC (96,390 rows), queue consuming. Media reserve stays 750GiB (=max(750GiB, 20% of vault)); the disk at 93% is the constraint - lowering it cannot resume history media anyway.

# REALTIME DELIVERY + STATUS SPLIT (2026-12-18): per-source feed unblocked, hourly ledger
Hourly status now sends a short ledger first (title, Attention/Next, dashboard link) and then one muted message per detail group (ingestion, rate limits, operational, vault, backups, freshness, browser ingest, queues, dead/degraded); the digest body keeps its full detail. The per-source topics were empty because collectors had no Redis access: realtime_media_deliveries showed 458,612 stored_only/redis_unavailable (latest 2026-12-18 03:04 UTC) and no collector env carried REDIS_*. Added REDIS_PASSWORD to the 17 media-writing collectors + browser_ingest in compose (REDIS_HOST already defaults to redis) so enqueue can connect; delivery verified after recreate. Unknown-source realtime posts now fall back to System alerts (402681) instead of Digests - that is the topic's purpose; delete it later if unwanted. TELEGRAM_THREAD_ID=404119 had only reached scheduler/watchdog/collector_telegram; realtime_feed, control_bot and control_executor were recreated so every notify-capable service defaults to Operations. Note for Bryan: the analyzer shutdown line seen in General came from the pre-redesign process still in memory before the analyzer's recreate; the new process sends the new format to Operations only.

# TELEGRAM MESSAGE GRAMMAR (2026-12-17): applied to status + watchdog, hourly stays in Digests
Coordinated with the analyzer session (canonical topics: Operations 404119, Alerts 404120, Review queue 404121, Digests 404122). Decision: the hourly status stays in Digests - it is a muted periodic digest, Operations carries interactive traffic, and Bryan routed it there 2026-12-16; the peer explicitly allowed "move or explain". New src/notifications/message_grammar.py (bold AREA · STATE title with a state symbol, one trailing "Open dashboard:" link, "…and N more" cap helper). Hourly status now titles ●/! Collector · healthy/attention needed, ends with Attention/Next only when a human must act + the link, and truncated lists say "…and N more". Watchdog notices, the decision card, and the scheduler still-stale escalation follow the same grammar. The 15-min delta now threads to briefing (was unthreaded -> General). "Watchdog lands in Operations" was not true: TELEGRAM_THREAD_ID was unset, so unthreaded notify-bot sends fell to General; set TELEGRAM_THREAD_ID=404119 and DASHBOARD_URL in docker/env/telegram_notify.env, recreated scheduler+watchdog (healthy, muted test delivered to Operations). Realtime per-source media feed unchanged. Verified: pytest notifications/scheduler/watchdog 222 pass, ruff clean, verify_env_split OK. Pre-existing failure, not from this change: tests/tools/test_compose_storage_root_hash.py frozen hash is stale against the committed compose (file unmodified in tree).

# TELEGRAM TOPICS WIRED (2026-12-17): live group topics mapped into env + containers recreated
Listed the forum topics read-only via an existing user account session (Bot API cannot list topics): General, Operations 404119, Alerts 404120, Review queue 404121, Digests 404122, plus the 20 source topics 402662-402681. Config applied: realtime_feed.env map += "briefing":404122,"alerts":404120; telegram_notify.env CONTROL_TELEGRAM_THREAD_ID=404119; compose mounts realtime_feed.env into scheduler (hourly/delta/error routing). Recreated scheduler, realtime_feed, control_bot, watchdog (all healthy, no log errors) and proved bot posting in Operations/Alerts/Digests with muted test messages. Review queue 404121 now receives decision cards via REVIEW_TELEGRAM_THREAD_ID (control replies stay in Operations 404119); bot privacy mode verified disabled (getMe can_read_all_group_messages=true).

# SIGNAL DESK TELEGRAM REVAMP (2026-12-16): Codex's partial implementation verified + completed
Control bot now accepts message updates (not only callbacks), gates group commands to CONTROL_TELEGRAM_THREAD_ID, threads replies/cards there (private DMs stay unthreaded), /help grouped by Check/Inspect/Change. Realtime source summaries + hourly status go muted to a named `briefing` topic; actionable incidents (notify_error, DB-unreachable status/delta) go to `alerts`; unknown sources fall back to briefing. Dashboard /telegram screen (accounts enable/disable, captured chats + message detail, realtime delivery audit) with Vitest coverage for loading, error+retry, account action, chat detail. Verified here: pytest tests/notifications 146 pass, tests/scheduler/test_memory_recovery 3 pass, tsc clean, vitest 5 files/16 tests, frontend build OK, ruff (uvx) clean on notifications, verify_env_split OK. Deploy-time pending: topic IDs in env, BotFather privacy-mode check, live Telegram inspection.

# T19 SPIKE RUNNING (2026-12-16): 7-day daemon launched, verdict ~2026-12-23
scripts/single_runtime_spike.py --daemon (pid at launch 2902244, log-dir /tmp/opencode/t19-spike): supervisor + 3 DB-heartbeating fixture children in unifiedcollector_spike DB, per-minute metrics.jsonl (children RSS, prod conns, heartbeat ages; baseline docker-stats hourly), one deliberate isolation kill at ~10min then respawn, auto-verdict at day 7 (compute_verdict vs ticket thresholds; prod freshness from T04 watchdog samples). First ticks verified: heartbeat age 1.8s, baseline 571.7MiB, prod conns 68-69. Verdict via: python3 scripts/single_runtime_spike.py --verdict --log-dir /tmp/opencode/t19-spike. Dependabot queue also cleared today (#37/#38/#40/#41 merged, #39 conflicted -> manual #54 setup-buildx v4.4.1).

# WAVE C (2026-12-16): T08/T14/T16/T18/T17/T09 done, T19 harness+baseline (7-day run pending)
T08: on-demand E2E seam tests/extension/test_e2e_contract.py (UC_E2E=1 gate, CI-skipped): real extension in Playwright Chromium (channel=chromium; system-Chrome/headless-shell drop --load-extension) -> route-fulfilled instagram fixture (__UC_HOOKED__) -> SW storage-seeded test bridge (8766, secret) -> disposable unifiedcollector_e2e DB. Verified HERE end-to-end: 401/no-secret + 400 bad_json rejections, ingest-upload retry dedupe by content_id (data_b64 inline; loopback URL is SSRF-blocked_url, <20KB images invalid_media), organic heartbeat row, SW/browser restart checkpoint preserved. Fixture discovery: bridge needs SOCIAL_INGEST_PREP_DB_ON_STARTUP=true for /health 200.
T14: pg_dump_backup manifest gains sha256+completed; scripts/pg_restore_drill.py (prefix-guarded throwaway DB, checksum, disk, restore via PG_RESTORE_CMD, smoke=migrations+tables+fingerprint counts vs manifest, media spot-check, always drops drill DB). LIVE drill passed here: real backup of e2e DB (0.5MB, sha256 sidecar) -> drill pass in 17s (185 migrations, 193 tables, counts match, media 1/1) via docker-exec pg shims.
T16: scripts/per_feature_success.py + CI junitxml/mapper/artifact steps (if: always); proposal categories A-D mapping, skipped reported separately; fixture hand-counted test + live CLI run green.
T18: src/export/analyzer_feed.py v1 JSONL (upsert PK+updated_at+row, tombstones by state diff; DEFAULT_TABLES incl composite social_users PK), lag_seconds in summary; consumer remains unifiedanalyzer-side separate work.
T17: src/core/quota_broker.py token buckets + rate-limit pins (fake-clock tests; bucket=2 third call deferred w/ reason); GitHub spider + Instagram collect adopters wired pass-through until a bucket is configured (no behavior change by default).
T09: scripts/extraction_measure.py + docs/research/2026-12-16-extraction-measurement.md: 2MiB fixture x4 runs identical hashes; yt-dlp current peak RSS 67.6MB vs streamed 28.6MB (delta mostly interpreter overhead at this size), temp bounded to output only. Verdict: adopt streamed for direct-media stage; yt-dlp extraction retained for page URLs.
T19: scripts/single_runtime_spike.py + docs/research/2026-12-16-single-runtime-spike.md: baseline split RSS 640.7MiB (profiles 251.4 / website 197.9 / search 191.4); short probe isolation PASS (kill one child, siblings continued); freshness+conns thresholds NOT measured — NO-GO until the 7-day parallel run is actually executed. Harness ready; operator/time-gated.
Deploy for Wave C: recreate collector_github + collector_instagram only (T17 wiring); T14 checksum applies next scheduled backup; T08/T09/T16/T18/T19 are test/script/CI/report only.

# WAVE B (2026-12-16): T05/T10/T13/T15 implemented (subfeed outcomes, FloodWait health, recon provenance, vault sweep)
T05: SubfeedOutcome + aggregate_overall_status + record_subfeed_outcome in BaseCollector; run() logs PARTIAL with per-subfeed detail and notify payload carries overall_status+subfeeds (legacy payload unchanged when no outcomes). Adopters: YouTube transcripts (bot-wall/no-VTT-empty/read-fail=error, unavailable/empty-after-parse=empty_valid, stored=success) and GitHub spider (nodes_failed>0 or pass exception=error). Fixture test mirrors primary-ok/transcript-fail acceptance.
T10: Telegram _handle_flood_wait already enforced server waits via AccountPool (verified real pool in test: is_available False until pinned expiry); added source_health mirror (last_error class + blocker flood_wait until <iso>) best-effort. _is_flood_wait classification pinned (auth errors excluded).
T13: migration 20261216_add_recon_provenance.sql (source/run_at/method/evidence_ref/scope_label; run_at=first-store); _store_observations populates provenance on every row + refreshes on conflict; summarize_run_modules (succeeded/failed/skipped + metered labels from policy) attached in service _run_once + format_report counts. Deploy order: schema_init applies migration BEFORE spiderfoot recreate.
T15: src/core/vault_sweep.py read-only sweep (missing/corrupt incl. zero-byte/size/sha, no-path, orphans with scan cap, hash-limit unverified bucket) + CLI; fixture test proves exact ID sets and zero writes (tree hash unchanged).

# WAVE A (2026-12-16): T11/T12/T03/T04 implemented (WA lifecycle seam+alert, watchdog health sampling)
T11: Baileys connection-close branches extracted verbatim into src/bridges/whatsapp/src/connection_close.ts (classifier + decisionFromConnectionUpdate); index.ts applies decisions. FakeSocket EventEmitter test drives deterministic 408 QR-expired (viewer 5s / idle 60s), 401/500/440, rapid-515 backoff+reset, generic backoff; npm test 17/17, tsc clean.
T12: new scheduler WaPairingAlertHandler probes bridge /health (fetch_whatsapp_bridge_health), tracks per-bridge needs_scan first-seen (injectable clock), alerts once per episode after WA_PAIRING_ALERT_AFTER_SECONDS (default 1800); complements decrypt-deferral BridgeUnpairedAlertHandler which cannot see a scan-waiting slot with no backlog. Collector whatsapp health gates verified: not-ready bridges skipped, success only via ready path.
T03+T04: src/watchdog/health_samples.py (pure uptime/coverage/restarts; missing=unknown; counter-reset semantics) + watchdog 60s sampler task recording all expected containers (paused=unhealthy) to tmp/watchdog_health_samples.jsonl (host ../tmp mount added to watchdog compose), 30d prune at 20MB, `--health-report --hours=N` CLI. Targeted tests green (63).

# T02 DONE (2026-12-16): pool caps trimmed Sigma 154->130, guard test live, post-change 24h sampler running
Trimmed explicit DB_POOL_MAX_SIZE in compose: collector_whatsapp 20->10 (measured peak 2), dashboard 16->6 (peak <=2), collector_spiderfoot 6->4, collector_website 6->4 (peak 4); telegram 16 untouched (saturates at cap, Dec-11 starvation lesson). Sigma+reserve(30)=160<=160 (within_budget=true). tests/test_pool_budget.py guards live compose (Sigma=sum, uncovered=[], budget); frozen compose hash updated. Affected 4 services recreated (--no-deps: schema_init transiently deferred on a lock_timeout, since cleared) and healthy on new pools; dashboard /tmp/pool24h-post.log sampler launched (first sample 70/200) — 24h post-change peak closes T02 acceptance when it finishes (~04:10 UTC Dec17).

# TRIAGE+FIX (2026-12-16): pool sampler closed, pause/recycle incidents recovered (root causes open), analyzer fixes verified live
1. Pool sampler DONE: `SUMMARY samples=288 peak=82 avg=66.8 window=86400s` (01:51 Dec15 -> 01:47 Dec16 UTC). T01 closed. T02 NOT closed: inventory Sigma=154 + reserve 30 = 184 > 160 budget (within_budget=false; boundary Sigma<=130) — observed peak 82/200 is comfortable in practice but maxima arithmetic fails -> trim >=24 from explicit maxima (whatsapp 20 / telegram 16 / dashboard 16 are the candidates; telegram 16 was a Dec-11 health-timeout fix, retest required) + `tests/test_pool_budget.py` guard + post-change 24h peak (spec'd with numbers). No max_connections raise.
2. collector_profiles was Docker-Paused (logs froze Dec15 18:15 UTC; no script/record pauses it anywhere) and was running again by 03:34 UTC Dec16 (unpause only, RestartCount=0, actor unattributed). snapchat/airbnb/pinterest/bluesky source_health fresh 03:29-03:31 UTC after ~9h stale. bluesky_posts confirmed live (7,310 rows and growing again post-unpause, migration landed).
3. Collector Chrome recycle gap: daily recycle ran 04:30:49 SGT Dec16 (success), chrome.service exited 04:33:31 and stayed dead — CDP 9223 down, ingest POSTs + vault backup frozen at 20:31 UTC for ~6.8h. Relaunched via `systemctl --user start unifiedcollector-chrome.service`: CDP up (25 tabs), extension heartbeats resumed 03:35 UTC, IG/FB/Strava/TikTok source_health fresh 03:35 UTC (X success still 20:01 UTC Dec15 at check — watch next cycle). Vault recovered on the next snapshot tick: ok=true, last_backup 2026-12-16T03:36Z, count=168, quality=10298.
4. Analyzer Dec15 fixes VERIFIED live: (a) vault DNS + /health fetch OK from unifiedanalyzer_analyzer (browser_cookie_vault resolves; ok=false is pre-existing snapshot-quality semantics, count=173); (b) BrowserMaintenanceHandler ticks ~15m writing tmp/browser_tab_maintenance_status.json — correctly recorded cdp_unavailable through the Chrome outage; audit file shows tab-budget pass 20:20 UTC pre-outage; (c) recon enrichment: post-fix 24h platform present 100% (3,261 obs) + platform_user_id 62.6% vs 0%/0% Dec13-14 (6,292 obs); puid-less remainder = non-target observations, analyzer entity-coverage (T18 contract).
5. Phase 1+2 leftovers CONFIRMED: bluesky_posts table+rows live; TG topic routing wired (REALTIME_POST_FEED_SOURCE_THREAD_MAP_JSON in realtime_feed.env, parser src/notifications/realtime_feed.py, topics created Dec14).
Operator pending: WhatsApp bridge-2 QR scan (health: awaiting_scan, needs_scan=true, QR looping on 408 expiry; bridge-1 ready). Agent watch: X source_health last_success still 2026-12-15T20:01Z at last check (stale since before the recycle; extension heartbeats resumed 03:35 UTC, X cycle pending). GHunt login done (creds complete, spiderfoot mounted); extension reload done (1.23.136).
Specs written: .agents/tickets/2026-12-13-competitive-upgrade/specs-t03-t19.md — waves A=T11->T12 + T03->T04, B=T05/T10/T13/T15, C=T08/T14/T16/T18/T17/T09/T19.

# CONTENT.TS SPLIT (2026-12-15): 6104 -> dispatcher 948 + shared 1605 + instagram 923 + tiktok 943 + x 740 + dom 785 + lemon8 293 + strava 381. Phases: shared infra (9b437e18), lemon8/strava+revisit generics (962d0c36), tiktok (bb5b0fe3), instagram (a76767c3), x+dom (e1334e81) + test-shape fixes. Cross-module deps via hooks (X header capture, IG revisit budget, one-shot reload) to avoid shared->platform cycles. Operator: reload unpacked extension in Chrome to pick up new dist.

# ANALYZER DEGRADED-SIGNAL FIXES (2026-12-15): cookie vault evidence + recon orphan rate
Root causes: (1) browser_cookie_vault on host network -> no Docker DNS name -> analyzer (same unifiedcollector_default net) direct :8790 fetch failed, all cookie_vault_* evidence 0/null despite vault healthy (167 cookies, quality 10297, restorable). (2) browser maintenance status only written by Windows PS1 loop -> browser_maintenance=None on Linux. (3) Recon orphan: seeds lacked platform/platform_user_id in scope (social_users 442/1073 in 24h) and observations raw_json had platform/puid 0/2857; analyzer resolves entities by username only.
Fixes: vault off host-net -> bridge + host-gateway CDP (prod+dev compose); new scheduler BrowserMaintenanceHandler records CDP tab audit + terminal state to tmp status/audit JSON (dashboard already mounts ../tmp, scheduler now too + host-gateway); recon_seed enriches scope (platform, platform_user_id, username; collection_targets seeds use target_name handle not numeric target_id); observation store merges target identity into raw_json and drops echo modules at source. Analyzer contract proposal (report): resolve by (platform, platform_user_id) link + create entities for genuinely new social_users usernames - orphan is mostly analyzer entity-coverage lag, not bad collector data.
Also: duplicate opencode pid 54731 closed by operator request (other 3 legit sessions untouched); GHunt creds present (3708B) - spiderfoot recreate at deploy picks up mount.

# FOLLOW-UPS (2026-12-15): ghunt installed on host (~/.local/share/ghunt-venv, ghunt 2.3.4 on PATH via ~/.local/bin; default creds ~/.malfrats/ghunt/creds.m per ghunt objects/base.py) - operator runs `ghunt login`, then recreate spiderfoot. Opencode procs verified legit distinct projects (analyzer/musicstream/unifiedcollector/theprawnhunter) - none killed. Collector Chrome restarted via unifiedcollector-chrome.service (tabs respawned, avail RAM 1.4G->8.1G); daily 04:30 recycle timer enabled (units in scripts/systemd/). F1c revised: modern telegram already blob-deduped (109,812 excess rows share files); unified 7 distinct-path groups to 1 path + deleted 7 dup-extension files; legacy 77,418 excess rows point at already-missing /media/telegram files (no disk saving). F1b skipped per operator. Media purge trigger: free <50G -> keep 120d.

# RENAME (2026-12-14): bridges.ig_ingest -> bridges.browser_ingest (F11). Routes unchanged; migrations untouched. WA both paired ready. GHunt creds.m empty-dir artifact removed; login still operator action. Host RAM: 4 stale opencode ~17GB RSS, swap full; recycle timer inactive here. Retention trigger: media purge only if free <50G, keep 120d. 24h pool sampler running in dashboard ctr (/tmp/pool24h.log).

# PHASE 1+2 FULL-SEND (2026-12-14): env/CI/purge/SPA/topics/auto-seed/bluesky/EJS/recon-arm
Plan: terminal spec in session (Phase 0 A1-A6 done 2026-12-14; Bryan answers: priority telegram>instagram>whatsapp>beeper>strava>tiktok, recon all-authorized, targets auto-find/auto-add, ASAP window, media keep-all unless forced then 120d).
Landed in code (see commit): env-split FAIL 48->0 (18 vars documented); dead ci.yml removed, frontend CI job added; F1a purge (pacing 12.7M->135k rows via swap, browser_ingest_events >90d deleted 1,893,502 batched, profile_probe terminal rows deleted, paypal pending->skipped (PayPal retired by migration 20261105), github_spider_queue terminal 55,794 deleted, cleared WA session dirs removed via bridge container); SPA slimmed to kept routes incl whatsapp/link QR (per-platform feeds/graph/accounts/settings pages deleted, API untouched); TG realtime_feed per-source topic routing via REALTIME_POST_FEED_SOURCE_THREAD_MAP_JSON (20 topics created in The Prawn Hub 402662-402681, recorded in docker/env/realtime_feed.env; control topic unchanged); env generator scripts/gen_service_env.py; pool sampler scripts/pool_sampler.py (65s sample peak 67/200, caps unchanged); auto-seed targets (src/core/auto_target_seed.py + CLI auto-seed-targets + scheduler handler, live-seeded 301 rows at limit 50/source, strava 0 candidates format); bluesky_posts migration + author-feed post rows; YouTube deno 2.9.9 in collector image (live-proven: formats withheld without EJS solver, listed with deno); recon policy r4 (email+ip types, maigret sibling on) - rotate/activate at deploy; SYS_PTRACE removed from prod compose (docker/compose.debug.yml overlay), docker.sock accepted-risk documented in compose header; bridge _save_posts batched executemany flush w/ per-item fallback; github spider runtime batch 20->60 (queue 1.8M pending ~208/h claimed at audit); website runtime timeout 3600->900 (230/260 errors were wall-clock cap); frozen compose hash updated; slow credential test given 180s timeout (pre-existing ~28s).
Operator pending: WhatsApp QR scan (dashboard page opened in Chrome; bridges awaiting_scan), GHunt interactive login (~/.malfrats/ghunt/creds.m absent - bin+mount ready).
Next: deploy (pull GHCR, recreate affected, recon rotate+activate, schema_init), verify healths + topic routing + bluesky_posts table.

# RESEARCH (2026-12-13): Competitive-upgrade proposal complete, awaiting Bryan's pick

Proposal: `docs/research/03-unifiedcollector-competitive-upgrade-proposal-2026-12-13.md`
(raw Cairn harvest: `docs/research/02-unifiedcollector-cairn-harvest-2026-12-13.md`,
E14 project `proj_002`, also saved on E14 under its `docs/research/02-…`).
Bryan approved all items 2026-12-13 → tickets (19, DAG, evals as acceptance):
`.agents/tickets/2026-12-13-competitive-upgrade/tickets.md` (T01 startable now).
No code edited, nothing committed. Note: `docs/` is gitignored — the two
`docs/research/` files are local-only until force-added on commit.
Published HTML: https://35z0xgqp7drt.postplan.dev (local:
`artifacts/unifiedcollector-competitive-upgrade-2026-12-13.html`, scrubbed —
no hostnames/IPs/secrets; check_html passed).
WAVE 1 MERGED + DEPLOYED 2026-12-13 (full-send): PR #46, squash commit 72bf3671
on main — T01 pool sampler (Σ=154, live peak ~62), T06 collector_profiles
consolidation, T07 bridge author batching. Deployed same day: browser_ingest +
collector_profiles recreated (already ingesting, 102 POSTs/6m at verify), old four
probe containers removed after watchdog/scheduler/control_executor were also
recreated — the pre-recreate watchdog had resurrected the stopped old probes
once (in-memory old EXPECTED set). Post-deploy verified: 32 unifiedcollector
containers all healthy; snapchat/airbnb/bluesky/pinterest source_health fresh
within minutes via collector_profiles only. Known reds accepted with disclosure on the PR:
env-split-verify (pre-existing on main, identical 48) and CodeScene delta
(new-file 8.16/10). Remaining tickets T02–T05, T08–T19 in the ticket board.

# CURRENT TASK (2026-12-05): Fix all masked secondary-feed failures

Full brief: `.agents/handoffs/2026-12-05-masked-feed-triage.md`. All fixes
below are committed to main and deployed (containers restarted / extension
reloaded the same day). Earlier fixes of this pass are in JOURNAL.md.

LIVE-VERIFIED 2026-12-05: youtube_transcripts + youtube_comments,
strava_activity_comments, snapchat_spotlights, instagram_comments,
tiktok_comments (first ever), snapchat media in vault (first ever),
telegram_message_locations (8 pending rows extracted), bluesky receipt.

ROUND 3 (2026-12-05 afternoon), all committed + deployed:
- IG GraphQL: /api/graphql replies text/javascript, which fetchJson
  rejected; gql() now parses the body itself (this is why no IG
  story/profile rows landed after round 2).
- IG tagged posts: PolarisProfileTaggedTabContentQuery (doc id in IG_GQL).
- strava_segments + new strava_segment_efforts: parsed from the activity
  page's preloaded pageView.segmentEfforts() (no API creds needed); start/
  end lat,lng filled from stored GPS streams. Live: 23 efforts/11 segments.
- TikTok DM capture deleted completely (inject hook, purge CLI, status
  queries, tables dropped via 20261205_drop_tiktok_dm_tables.sql). IG DMs
  stay on Beeper (untouched).
- Telegram: location + join-queue loops now start at the top of
  collect(); the startup backfill blocks for hours and never reached them.
- FB walk: app-surface paths (privacy, settings, onthisday...) excluded;
  tab returns to feed from any non-person surface.

ROUND 4 (2026-12-05 late):
- FB walk: facebook.com evicts unknown localStorage keys, so the walk
  counter/seen-list kept resetting and every walk re-picked the same Page.
  Walk state now in chrome.storage.local; non-person handles are saved
  with is_person=false (drops them from the pool, keeps Page header data).
- X: profile header captured before the "Try again" recovery navigates.
  X itself throttles the account (try_again_empty_state on /home, then a
  server cooldown), so profile visits only happen between cooldowns.

ROUND 5 (2026-12-05/06, subagents + orchestrator), all committed + deployed:
- YouTube (956e710a, a7e9d209): oversize videos left audio-only files
  stored under the wrong id, so the same 75 videos were re-downloaded
  forever. Fixed id mapping, and oversize videos are now skipped before
  download (>900M). New videos: 0 after 18:14, then 387/819/292 per hour.
- TikTok comments (00d2df40): also fetched for feed posts (were video-page
  only). 9 per 6h before, 42 in about 17 min after.
- Snapchat (4a4a9353, 35c0d7d2): highlights read from App Router RSC tiles;
  native queue claimed by oldest-due (failed rows were starved). First new
  highlight since 12-01 at 22:31.
- GitHub (1eb09724, eee56faa, bcb8985e): per-page errors no longer fail
  whole rows; 404 rows marked gone; fan-out bounded; claim index (12.6s ->
  0.1ms). About 2/day -> 15-20/h done, 0 failed. 19,670 junk pending rows
  set to 'skipped' (reversible); 12,456 failed rows requeued.
- X (77063ed4, a80f6913): queued-profile visit on a timer before revisits;
  author profiles now saved from X's own GraphQL user results, because X
  shows "Try again" on profile timelines.

ROUND 6 (2026-12-09, Bryan approved all three decisions), deployed:
- GitHub: concurrency 1 -> 4 (f1bb0933). Throughput was still DB-bound
  (each token ~270/5,000 calls/h): commit edges copied the full commit JSON
  and re-enqueued the same author per commit. Slimmed + memoized
  (5d030cfd); throughput re-measure pending.
- YouTube: >900M videos retried at 480p then 360p (1ff51bbb); 119
  skipped rows requeued; first low-res archive confirmed. mem_limit
  384m -> 1536m: the cgroup had hit its cap 886k times and restarted 8x;
  now the anon set is ~124 MB, the rest is reclaimable page cache, 0 OOM kills.
- Snapchat: SNAPCHAT_FOLLOW_EDGE_ALLOWLIST (untracked .env) exempts the two
  approved accounts from follow_edge_missing (194e3357); both scraped,
  26 new highlights.
- Kernel OOM kills in the window were Telegram (19:10 UTC 12-08, healthy
  since its 22:36 restart, peak 216/384 MB) and unifiedanalyzer_scheduler
  (another project), not YouTube.

X PROFILES LIVE 2026-12-06 (5b580733, 0ae508a4): author profiles from X's
own GraphQL (32 complete rows in the first minutes). Gotchas: uBlock
scriptlets subclass XMLHttpRequest twice (patch the current prototype);
X user results no longer have legacy{} (relationship_counts, tweet_counts,
profile_bio); authors sit ~14 levels deep (scan cap 24 for X).

BY DESIGN / OPERATOR: whatsapp QR re-pair (Bryan handling).

WS1 (2026-12-09, source commit 99e48dfa): Strava backfills pre-12-05
activities with `segment_effort_backfill`, preserves failed pages, stops on
429 with `strava_activity_page`, and only stamps `page_scraped_at` on HTTP
200. Full Strava tests + live checks: +280 efforts, 31 checked markers,
candidates shrink, no new tracebacks/429s.

WS2 (2026-12-09, source commit d590a3ef): YouTube subtitle 429s now mark
`rate_limited` without touching `last_transcript_attempt_at`, set the
persisted `transcripts` dynamic cooldown, stop that pass, and let comments
run. Full YouTube tests; live 429 produced one `rate_limited` row, one
transcripts rate-limit event, blocked cursor, transcripts 4->5/6h.

WS3 (2026-12-09, source commit e2451f48): TikTok comments page up to
100/video, fetch one page for top 3 parents with replies, preserve
`parent_comment_id` through bridge upserts, track dwell in
`chrome.storage.local`, and use real video authors. Live shape validated
via CDP; extension + bridge tests pass; final live re-read at
2026-12-10 01:35 UTC showed 7 `parent_comment_id` rows and 23 TikTok
comments in 6h.

WS4 (2026-12-09, source commit 90ef395d): Snapchat claims/finishes up to
8 profiles per cycle sequentially, paces 4-9s, stops on 429 or 3 timeouts,
records `snapchat_public` cooldown, throttles seeding to 15m, and uses
24h Snapchat revisit. Relevant native tests pass; live cycles log
`processed: 8` and completions rose 49->91 in the trailing hour with no
429/tracebacks in the checked window.

WS5 (2026-12-09, source commit a1c6a718): GitHub buffers commits, edges,
and enqueues; dedupes edges/enqueues; flushes in one transaction with
edge fallback; flushes repo content finally and after branches; Phase 2
buffers weak fanout and neighbors. Full GitHub tests pass; live flush
probe inserted a commit (`commit_before=0 commit_after=1 progress=1`) and
real spider cycles continued with no buffered-edge/traceback lines.

TAGGED_IN + TUNING (2026-12-11, commits b49e2f04, d64550f1, b12421b8,
1b201fa7): Instagram emits explicit `tagged_in` pairs (deduped in Python,
unique `(tagged_user_id, tagger_user_id, platform_post_id)`); live rows
53 total. Snapchat tuned to 16/cycle, 2-4s pacing (trailing hour ~293-310,
10m buckets ~40-61). GitHub tuned to concurrency 6, API delay 1.0s, user
delay 0.25s, spider caps repos=3/commits=30/issues=10/neighbors=100
(trailing hour ~159-231 done; tokens ~2.5-3.4k remaining of 5k each).
TikTok dwell guard also fires during active revisits; 2h sampler #1 had
one 765s video run, sampler #2 one 901s run before the revisit-bypass fix.

ROUND 7-9 detail archived to .agents/handoffs/2026-12-14-state-archive.md.

Older 2026-12-03 state (platform restoration, extension hazards, vault-path
flag, operator pause/resume, login verification method) moved to
`.agents/handoffs/2026-12-03-state-archive.md`.
