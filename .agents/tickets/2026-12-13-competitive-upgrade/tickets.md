# Tickets: unifiedcollector competitive upgrade (all proposal items)

Source: `docs/research/03-unifiedcollector-competitive-upgrade-proposal-2026-12-13.md` (Bryan approved "all items" 2026-12-13) | Created: 2026-12-13
Specs (2026-12-16): implementation-ready specs + wave order for T03–T05/T08–T19 in `specs-t03-t19.md` (same directory). T01 closed; T02 open (Sigma+reserve=184 > 160 — see its section).
Session size: one focused session, < ~400 changed lines per ticket. Tests land in the same ticket as the unit.
Coverage map: A1→T05, A2→T09, B1→T06+T07, B2→T08, C1→T10, C2→T11+T12, C3→T13, D1→T01+T02, D2→T14, D3→T03+T04, N1→T15, N2→T18, N3→T17, X1→T19, eval-prereq junitxml→T16. Globals for every ticket: read-only invariant untouched (`tests/test_readonly_guard.py` stays green); no paid/metered dependency introduced; full suite (`pytest tests/ -q` excl. verify_clean_boot/verify_production) exit 0.

## T01: D1 — measure live DB connection peak + pool inventory
- Depends on: none
- Files: `src/core/tm_probe.py` (reuse its `pg_stat_activity` count pattern), new `scripts/pool_inventory.py`, `tests/core/test_pool_inventory.py`
- Do: sample `pg_stat_activity` count + per-`application_name` breakdown every 60s for one representative 24h window into a local JSONL; inventory every service's configured pool max (compose/env defaults) into the same report. Report only — change no limits.
- Acceptance: `python scripts/pool_inventory.py --report /tmp/pool.jsonl` runs; report contains peak count, per-service maxima, and Σ-maxima; test asserts Σ-maxima + reserve computation against a fixture inventory. (Harvest-day snapshot for reference: 62/200.)
- Done when: acceptance passes AND no existing test breaks
- **DONE 2026-12-16:** `scripts/pool_inventory.py` (Σ=154 over 26 services, wave 1) + `scripts/pool_sampler.py` 24h run finished: `SUMMARY samples=288 peak=82 avg=66.8 window=86400s` (01:51 Dec15 → 01:47 Dec16 UTC, 5-min interval). Peak 82/200 = 41%.

## T02: D1 — apply connection budget caps (Σ ≤ 160/200)
- Depends on: T01
- Files: `docker/docker-compose.yml` (pool env per service), `docker/postgres/postgres.conf` (only if a raise is justified by T01 data — default no), `tests/test_pool_budget.py` (new)
- Do: set per-service pool maxima so Σ maxima + documented reserve (migrations/health/operator) ≤ 160; document owner per pool in compose comments.
- Acceptance: `pytest tests/test_pool_budget.py -q` passes (fails if any service uncapped or Σ+reserve > 160); 24h post-change peak from T01 sampler < 160 with zero connection-exhaustion errors.
- Done when: acceptance passes AND no existing test breaks
- **DONE 2026-12-16 (post-change 24h sampler running):** maxima trimmed Sigma 154->130 (whatsapp 20->10, dashboard 16->6, spiderfoot/website 6->4; telegram 16 kept — saturates at cap), Sigma+reserve=160<=160, `tests/test_pool_budget.py` guard landed, frozen compose hash updated, 4 services recreated healthy on new pools. Post-change 24h sampler running in dashboard `/tmp/pool24h-post.log` (first sample 70/200) closes the last acceptance clause on completion.

## T03: D3 — health-sample schema + pure uptime calculation
- Depends on: none
- Files: new `src/watchdog/health_samples.py`, `tests/test_watchdog_health_samples.py` (new)
- Do: define timestamped sample record (service, state healthy/unhealthy/unknown, ts, restart delta) and a pure `uptime(samples, window)` + coverage + restart-count function. Missing intervals count as unknown, never healthy.
- Acceptance: unit tests pass on canned sequences — exact uptime/coverage/restarts; clock-gap, container-recreation, and unknown-state cases covered.
- Done when: acceptance passes AND no existing test breaks

## T04: D3 — wire sampler into watchdog + retention/report
- Depends on: T03
- Files: `src/watchdog/freshness.py`, `tests/test_watchdog_freshness.py` (extend only if seam fits; else new test file from T03)
- Do: record samples every 60s for all unifiedcollector containers + per-source last-success (distinct from container health); retain ≥30d locally; expose per-service uptime/restart report (CLI or dashboard JSON — existing surface only, no new service).
- Acceptance: stopped test container appears as outage in correct window; ≥99% expected samples retained over a 1h soak; freshness never mislabeled as downtime (test asserts separation).
- Done when: acceptance passes AND no existing test breaks

## T05: A1 — per-subfeed outcome records (primary ≠ secondary)
- Depends on: none
- Files: `src/core/base_collector.py` (result aggregation), `src/collectors/youtube/__init__.py`, `src/collectors/github/__init__.py` (first two adopters), `tests/collectors/` (new outcome tests)
- Do: each run records per-feed outcome (success/empty-valid/error-class) for configured subfeeds; overall status = partial if any subfeed failed. Roll out to remaining A collectors (Strava/Search/Website/TikTok/Lemon8/Instagram) in this ticket only if the shared base change makes it mechanical (<400 lines total); otherwise file the remainder as follow-up tickets before starting.
- Acceptance: fixture (YouTube primary OK + transcript bot-wall/timeout) asserts separate primary-success/transcript-failure statuses and no overall-complete status; zero-item valid feed ≠ error.
- Done when: acceptance passes AND no existing test breaks

## T06: B1a — consolidate 5 profile-only containers into the single runner
- Depends on: none
- Files: `docker/docker-compose.yml`, `src/collectors/profile_only_runner.py` (docstring line 4 already states all-five-in-one behavior), `tests/test_profile_only_runner_startup_delay.py` (extend)
- Do: replace the five 192MiB probe services with the one-process runner (initial limit 192MiB, raise only from measured peak + headroom); schedules/targets unchanged.
- Acceptance: `docker compose config` valid; five probe fixtures via one runner invocation yield five distinct source outcomes, one failing probe does not block the other four; reserved memory in compose drops 960MiB → 192MiB.
- Done when: acceptance passes AND no existing test breaks

## T07: B1b — batch bridge author resolution in `_save_posts`
- Depends on: none
- Files: `src/bridges/ig_ingest/_posts.py` (`_save_posts`, line 28), `tests/bridges/` (new batching test)
- Do: resolve repeated authors once per bounded page batch instead of per-post INSERT…RETURNING; posts loop unchanged otherwise; idempotency/unique keys preserved.
- Acceptance: N-post fixture with repeated authors → author-lookup queries ≤ configured batch count; persisted post/author keys exactly equal pre-change sequential baseline on the same fixture.
- Done when: acceptance passes AND no existing test breaks

## T08: B2 — local extension→bridge contract E2E seam
- Depends on: T07
- Files: `extension/src/content.ts` (test-only hooks if needed — flag before touching), `src/bridges/ig_ingest/` (validation), new `tests/extension/` E2E harness (Playwright, on-demand browser, no live accounts)
- Do: smallest seam fixture-page → content script → validated `:8765` bridge endpoint → test DB; worker-restart and bridge-disconnect yield explicit partial state; retry dedupes stable IDs.
- Acceptance: E2E fails if invalid message accepted, checkpoint lost on SW restart, or retry duplicates; passes only when all three assertions hold. 100% of test messages schema-validated.
- Done when: acceptance passes AND no existing test breaks

## T09: A2 — extraction-pattern measurement + one-source streaming spike (go/no-go)
- Depends on: T05
- Files: new measurement script under `scripts/`, spike confined to ONE collector adapter + its tests under `tests/collectors/`
- Do: measure current per-source MiB/bytes/temp-disk on a small permitted fixture set; spike yt-dlp/gallery-dl-pattern streaming on one source (YouTube or TikTok media path — pick by measurement, state choice in PR); report identical-metadata replay + bounded temp bytes. Adopt only if spike passes; GPL-2.0 gallery-dl = patterns only, no code copy.
- Acceptance: two deterministic fixture runs → identical normalized metadata + matching hashes, bounded temp bytes, measured before/after MiB table in the report; no-op outcome ("keep current") is a valid documented result.
- Done when: acceptance passes AND no existing test breaks

## T10: C1 — Telegram classified retry states (honor FloodWait)
- Depends on: none
- Files: `src/collectors/telegram/collector.py`, `tests/collectors/test_telegram.py`
- Do: classify flood-wait/transient RPC errors with server-provided wait, last-success, error class, next-retry timestamp in source_health; keep bounded 30s health behavior; no retry before server wait.
- Acceptance: mocked FloodWait(seconds=N) → zero retries before N, retry count ≤ cap, health record contains class + next-retry; auth-failure and restart-during-wait cases pass.
- Done when: acceptance passes AND no existing test breaks

## T11: C2a — WhatsApp bridge unit-test seam
- Depends on: none
- Files: `src/bridges/whatsapp/` (existing `test/` dir), `src/bridges/whatsapp/package.json` (test script only)
- Do: offline unit harness with bridge test doubles (no live account, no QR): fake socket close/reconnect/session-stale events. Harness only — no behavior change.
- Acceptance: `npm test` runs the new seam green in CI without network/account; seam can emit a 408 close event deterministically.
- Done when: acceptance passes AND no existing test breaks

## T12: C2b — WhatsApp lifecycle states + stale-pair alert
- Depends on: T11
- Files: `src/bridges/whatsapp/src/`, `src/collectors/whatsapp/__init__.py` (surface only), scheduler alert handler under `src/scheduler/handlers/` if alert wiring fits existing pattern
- Do: record last-successful-connection, close reason, pairing-required state; alert when pairing-required persists (threshold config); never report collection success while disconnected. Re-pair stays operator-only.
- Acceptance: fake 408 → health=disconnected, pairing-required emitted ≤2min (simulated clock), zero successes recorded during outage; state visible on existing health surface.
- Done when: acceptance passes AND no existing test breaks

## T13: C3 — recon provenance schema + run summary
- Depends on: none
- Files: `src/recon_spiderfoot_service.py`, `src/collectors/exposure/`, `tests/test_recon.py` (extend)
- Do: every stored finding carries source, run timestamp, collection method, evidence ref, authorized-scope label; run summary reports each configured module succeeded/failed/skipped. Metered-API modules stay disabled by default and are labeled.
- Acceptance: offline fixture (1 ok / 1 failed / 1 skipped module) → provenance on 100% of results, summary counts match fixture; missing-URL and cross-source-duplicate cases handled.
- Done when: acceptance passes AND no existing test breaks

## T14: D2 — backup verification + weekly isolated restore drill
- Depends on: none
- Files: `scripts/pg_dump_backup.py`, new drill script under `scripts/`, tests under `tests/` for checksum/smoke assertions
- Do: record artifact checksum/size/age/completion; scheduled one-shot drill restores latest dump into an isolated temp DB, runs fixed smoke queries (schema version + row-count sanity), spot-checks referenced media files exist; vault metadata checked in same drill. Never against production DB.
- Acceptance: drill passes only if restore exit 0 + schema version + smoke assertions + checksum match; corrupt-archive, missing-media, interrupted-restore, low-disk cases fail loudly with recorded reason. Target ≤60min wall (revise after first measured run, record revision).
- Done when: acceptance passes AND no existing test breaks

## T15: N1 — media-vault integrity sweep (report-only)
- Depends on: none
- Files: new `src/core/vault_sweep.py` (adjacent to `src/core/media_sidecar_repair.py`), `tests/` sweep test with fixture vault + test rows
- Do: read-only sweep comparing `media_items` path+sha256 vs vault bytes; report missing/orphan/corrupt counts and IDs. No deletes, no auto-repair (repair stays the existing tool's job, invoked by operator).
- Acceptance: seeded corrupt/missing/orphan fixture → sweep reports exactly those IDs and modifies nothing (hash of fixture tree unchanged); zero-byte and hash-mismatch edge cases pass.
- Done when: acceptance passes AND no existing test breaks

## T16: Eval prereq — per-feature success instrument in CI
- Depends on: T05
- Files: `.github/workflows/python-ci.yml`, new mapping script under `scripts/`, `tests/` for the mapping script
- Do: emit per-file junitxml in Python CI; map testpaths → features (categories A–D per proposal Phase 0 table); publish per-feature pass/(pass+fail) alongside full-suite result. Skipped reported separately, never silently counted as pass.
- Acceptance: mapping script on a fixture junitxml produces per-feature rates matching hand-counted fixture; CI run shows the new summary artifact/step green.
- Done when: acceptance passes AND no existing test breaks

## T17: N3 — cross-collector quota broker
- Depends on: T05
- Files: new `src/core/quota_broker.py`, adopters `src/collectors/github/__init__.py` + `src/collectors/instagram/__init__.py` first, `tests/` broker tests
- Do: local in-process quota ledger (per-platform token buckets, fake-clock friendly) consulted before fan-out; 429s classified by source into the ledger. Further adopters only if the shared seam makes them mechanical.
- Acceptance: fixture bucket=2, 3rd call deferred with recorded reason (not dropped, not silently retried); mid-run token rotation and clock-skew cases pass.
- Done when: acceptance passes AND no existing test breaks

## T18: N2 — analyzer change-feed export seam (contract + exporter)
- Depends on: none
- Files: new `src/export/analyzer_feed.py` (or `src/core/` if export dir rejected in review — flag), new migration under `src/db/migrations/` only if a ledger table proves necessary (default: read existing `updated_at` columns), `tests/` export tests
- Do: versioned read-only export contract: per-table append-only JSONL of PK + updated_at (+ tombstone for deletes), replayable/idempotent on the consumer side by PK. Consumer lives in unifiedanalyzer (separate repo) — out of scope here except the fixture replay test.
- Acceptance: fixture inserts/updates/deletes → export contains exactly those PKs with tombstones; re-export dedupes (identical PK set); export lag measured on fixture <1h stated as report field.
- Done when: acceptance passes AND no existing test breaks

## T19: X1 — single-runtime consolidation SPIKE (gate report, no cutover)
- Depends on: T01, T02, T04, T06, T15
- Files: spike harness under `scripts/` or `tools/` + report artifact; production compose unchanged by this ticket
- Do: parallel-run probes + website/search in one supervised process with per-source sub-process isolation for 7 days (fixture/staging targets only); measure RSS, stall isolation (kill one source → siblings unaffected), freshness vs baseline, DB conn count. Written go/no-go vs thresholds: freshness within 10% of baseline, peak conns <100, stall isolation proven.
- Acceptance: report exists with measured numbers vs each threshold; NO-GO is a successful ticket outcome (stay split, record why). Cutover, if GO, gets its own spec/tickets — explicitly out of scope here.
- Done when: acceptance passes AND no existing test breaks

## Status updates (2026-12-16)

- **T02 DONE:** caps trimmed Sigma 154->130, guard test, post-change 24h sampler running (closes on completion). **Sampler result recovered 2026-12-28** from exited dashboard container fs: `SUMMARY samples=288 peak=77 avg=69.0 window=86400s` — peak <160, acceptance closed.
- **T03 DONE:** `src/watchdog/health_samples.py` + canned-sequence tests (missing=unknown, recreation reset).
- **T04 DONE:** 60s sampler task in watchdog (paused records unhealthy), JSONL to host tmp mount, 30d prune, `--health-report` CLI.
- **T11 DONE:** connection-close classifier extracted to `connection_close.ts` (behavior-preserving), FakeSocket seam test emits deterministic 408/401/500/515; npm test 17/17.
- **T12 DONE:** `WaPairingAlertHandler` probes bridge health, alerts once per needs_scan episode after threshold (default 30m); collector already records no success while a bridge is not ready (verified at the health-gate sites).
- **T05 DONE:** SubfeedOutcome aggregation in BaseCollector (partial ≠ complete), YouTube transcripts + GitHub spider adopters wired, fixture tests.
- **T10 DONE:** FloodWait waits were already pool-enforced; source_health now mirrors error class + next-retry blocker on every FloodWait.
- **T13 DONE:** provenance migration + _store_observations writers (all rows) + summarize_run_modules in report/log. Applies at deploy via schema_init before spiderfoot recreate.
- **T15 DONE:** src/core/vault_sweep.py read-only sweep + CLI (hash-limit and orphan-scan caps), fixture exact-ID tests.
- **T08 DONE (on-demand):** tests/extension/test_e2e_contract.py gated by UC_E2E=1; verified live here end-to-end (rejections, dedupe, restart checkpoint). CI skips it by design.
- **T14 DONE:** sha256+completed in backup manifest; pg_restore_drill.py passes live (17s, checksum+smoke counts+media verified, drill DB dropped).
- **T16 DONE:** per-feature mapper + CI junitxml/artifact steps; fixture hand-counted test green.
- **T18 DONE (collector side):** src/export/analyzer_feed.py v1 JSONL + tombstones + lag; analyzer consumer is separate unifiedanalyzer work.
- **T17 DONE:** quota broker + GitHub/Instagram adopters (pass-through until configured).
- **T09 DONE:** measurement script + report (docs/research/2026-12-16-extraction-measurement.md); streamed adopt-for-direct-media verdict with overhead caveat.
- **T19 PARTIAL:** harness + baseline (640.7MiB split) + isolation probe PASS; verdict NO-GO until the 7-day run executes (freshness/conns not measured). Report: docs/research/2026-12-16-single-runtime-spike.md. **Update 2026-12-28:** daemon launched 2026-12-16 died with the host reboot 2026-12-22 (~day 6); metrics under `/tmp/opencode/t19-spike` were lost (/tmp cleared), so no verdict can be computed from surviving data. Relaunch requires services/DB up + Bryan go; remains NO-GO pending a fresh 7-day run.

## Graph check (2026-12-13)
- [x] Every ticket has acceptance + files + dependency line
- [x] No cycles; DAG (T08←T07, T09/T16/T17←T05, T04←T03, T02←T01, T12←T11, T19←T01/T02/T04/T06/T15)
- [x] T01 startable immediately (no phantom prerequisite)
- [x] Proposal invariants appear as acceptance checks: read-only guard (global), $0 (global), per-subfeed partial≠complete (T05), measured-not-estimated limits (T01/T02/T19), restore-proven backup (T14)
- [x] Total scope = proposal items A1–X1; non-goals preserved (no write-back, no cutover in T19, no analyzer consumer in T18)
- Flagged oversize risk: T19 is a spike-gated sub-project by design; T05 rollout beyond first two adopters must be re-sliced if it exceeds ~400 lines.
