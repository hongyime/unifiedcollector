# Specs: competitive-upgrade tickets T03–T05, T08–T19 (+ T02 guard slice)

Written: 2026-12-16 (full-send triage). Source tickets + acceptance: `tickets.md` (same directory).
Every spec carries the proposal globals: read-only invariant untouched (`tests/test_readonly_guard.py` green), no paid/metered dependency, full suite exit 0 excl. verify_clean_boot/verify_production.
Current-state notes verified against the live tree/DB on 2026-12-16; paths below are Dec-16 truth (note `src/bridges/browser_ingest/`, not the old `ig_ingest`).

## Recommended wave order

| Wave | Tickets | Why now |
|---|---|---|
| A | T11 → T12, T03 → T04 | Both would have surfaced the 2026-12-15/16 incidents (WA bridge-2 `awaiting_scan` invisible for days; Docker-paused `collector_profiles` and dead collector Chrome left no outage record) |
| B | T05, T10, T13, T15 | T05 unblocks T09/T16/T17; T10 independent and small; T13 builds directly on the Dec-15 recon identity enrichment; T15 unblocks T19 |
| C | T08, T14, T16, T18, T17, T09, T19 | Deps land in A/B; T19 last (needs T04 + T15, plus a 7-day spike) |
| Anytime | T02 caps + guard | Ticket still OPEN: Sigma+reserve=184 > 160 (effort M: per-service peaks, trim >=24, guard test, post-change 24h peak) |

Dependencies already satisfied: T01 (done), T06 (done), T07 (done). T02 is still open (numbers measured, budget arithmetic fails — see its spec); T19 keeps T02 as a remaining dependency.

---

## T02 — apply connection budget caps, Sigma+reserve <= 160 (effort M, deps T01 done) [Anytime]

- Current (2026-12-16, `pool_inventory.py --inventory-only`): Sigma-max=154 over 26 services, reserve=30 -> 184 > 160, `within_budget=false` (boundary Sigma<=130, see `test_budget_status_boundary`). Observed 24h peak 82/200 means practice is comfortable; maxima arithmetic is what fails, so this ticket is OPEN, not no-change.
- Breakdown (explicit maxima are the trim candidates): collector_whatsapp 20, collector_telegram 16, dashboard 16, collector_spiderfoot 6, collector_website 6, twelve default-5 services (library default), rest <=4. Telegram 16 was raised Dec-11 to fix health-report timeouts (pool starvation) — trimming it back needs a health-timeout retest, not a blind cut.
- First slice: (1) measure per-service peaks (`pool_inventory.py --samples N --interval 60` per-application breakdown, or pg_stat_activity by application_name) over a representative window; (2) trim explicit maxima in compose/env so Sigma <= 130 (need >=24, example contingent on step-1 peaks: whatsapp 20->12, telegram 16->10, dashboard 16->10, spiderfoot 6->4, website 6->4 = -24), defaults untouched unless peaks justify; (3) recreate affected services, verify healths + zero exhaustion errors; (4) guard test `tests/test_pool_budget.py` asserting Sigma+reserve<=160 against the live compose parse (fails on any new uncapped service) + fixture arithmetic case; (5) post-change 24h sampler peak <160 (ticket acceptance; pre-change peak 82 already satisfies the spirit, but run it on the new caps).
- Files: `docker/docker-compose.yml` + `docker/env/*` pool envs, `tests/test_pool_budget.py` (new). `docker/postgres/postgres.conf` untouched (no raise justified).
- Decision on record: recommendation is trim-to-fit over shrinking the reserve; the alternative (formally accept reserve <30 with written rationale for migrations/health/operator headroom) is Bryan's call if trims regress telegram/dashboard health.

## T03 — health-sample schema + pure uptime calculation (effort S, no deps) [Wave A]

- Current: `src/watchdog/` contains only `freshness.py` (restart-on-stale) + `__init__.py`; no sample record or uptime math exists.
- First slice: new `src/watchdog/health_samples.py` with the sample dataclass/record (service, state healthy/unhealthy/unknown, ts, restart delta) and pure `uptime(samples, window)`, coverage, restart-count. Missing intervals = unknown, never healthy.
- Files: `src/watchdog/health_samples.py`, `tests/test_watchdog_health_samples.py`.
- Acceptance (ticket + delta): canned sequences incl. clock-gap, container-recreation (restart delta resets), unknown-state runs; hand-computed expected values in tests.
- Risks/decisions: state vocabulary must map 1:1 from watchdog's existing health checks in T04 — agree enum names here first.

## T04 — wire sampler into watchdog + retention/report (effort M, deps T03) [Wave A]

- Current: `src/watchdog/freshness.py` is the seam; no per-container sample retention. Incident evidence 2026-12-16: paused container and dead Chrome produced no outage window anywhere (source_health freshness only).
- First slice: 60s sampler recording container state for all `unifiedcollector_*` containers + per-source last-success (kept distinct from container health, per ticket). Retention >=30d. Report via existing surface only (watchdog CLI/JSON), no new service.
- Files: `src/watchdog/freshness.py`, `src/watchdog/health_samples.py` (T03), tests in `tests/test_watchdog_freshness.py` or the T03 test file.
- Acceptance (ticket + delta): stopped test container appears as outage in the correct window; >=99% expected samples over a 1h soak; freshness-vs-downtime separation asserted. Delta: a Docker-paused container must read unhealthy/down, not missing.
- Decisions: storage (JSONL files vs table) — pick in PR, <=30d retention must be enforced by the writer, not a cron assumption.

## T11 — WhatsApp bridge unit-test seam (effort S, no deps) [Wave A]

- Current: `src/bridges/whatsapp/test/` exists with offline `.cjs` tests (groups, image-processing, media-cache, messages-interactions); no fake-socket lifecycle harness.
- First slice: fake Baileys socket test double emitting connect/close(408)/reconnect/session-stale deterministically; assert bridge state transitions only — no behavior change.
- Files: `src/bridges/whatsapp/test/` (new seam file), `package.json` test script only if needed.
- Acceptance (ticket): `npm test` green offline, no network/account; seam emits a 408 close deterministically. This seam is T12's test bed — land it first.

## T12 — WhatsApp lifecycle states + stale-pair alert (effort M, deps T11) [Wave A]

- Current (much further along than the ticket assumed): the bridge `/health` already exposes `status` (`ready`/`awaiting_scan`), `needs_scan`, `registered`, `last_qr_at`, disconnect code/reason, history progress — verified live 2026-12-16 on both bridges. Bridge-2 sat in `awaiting_scan` with the QR looping on 408 expiry and nothing alerted a human.
- First slice (reduced scope): consumer only — scheduler/watchdog alert when `needs_scan`/pairing-required persists past a threshold (suggest 30 min, config), plus collector Whatsapp surface mapping so `source_health` never reads success while disconnected. Re-pair stays operator-only (already true).
- Files: `src/scheduler/handlers/` (alert handler, follow existing alert patterns), `src/collectors/whatsapp/__init__.py` (surface only), tests via the T11 seam + fake clock.
- Acceptance (ticket + delta): fake 408 → health=disconnected, pairing-required emitted <=2min simulated, zero successes recorded during outage, alert fires once per outage episode (no spam per tick). Delta: live-shaped fixture from the real `/health` payloads (ready + awaiting_scan) round-trips through the mapper.

## T05 — per-subfeed outcome records (effort M; L if rolled to all collectors, deps none) [Wave B]

- Current: `src/core/base_collector.py` aggregates run results; subfeed failures (e.g. YouTube transcript bot-wall) still risk reading as overall success. No per-feed outcome record exists.
- First slice: outcome record (success/empty-valid/error-class) per configured subfeed in base aggregation; overall status = partial when any subfeed failed. Adopters: YouTube + GitHub only.
- Files: `src/core/base_collector.py`, `src/collectors/youtube/__init__.py`, `src/collectors/github/__init__.py`, `tests/collectors/` outcome tests.
- Rollout rule (from ticket, keep): remaining collectors (Strava/Search/Website/TikTok/Lemon8/Instagram) join only if mechanical within ~400 total changed lines; else file follow-up tickets before starting.
- Acceptance (ticket): YouTube primary OK + transcript failure fixture -> separate statuses, never overall-complete; zero-item valid feed is not an error.

## T10 — Telegram classified retry states / honor FloodWait (effort S–M, deps none) [Wave B]

- Current: `src/collectors/telegram/collector.py` (+ helpers/mixins) exists; FloodWait handling is ad-hoc per call site, not a recorded retry state in source_health.
- First slice: classify flood-wait/transient RPC errors; record error class, server-provided wait, last-success, next-retry ts in source_health; enforce no retry before server wait (bounded retries). Keep the existing bounded 30s health behavior.
- Files: `src/collectors/telegram/collector.py`, `tests/collectors/test_telegram.py`.
- Acceptance (ticket): mocked FloodWait(seconds=N) -> zero retries before N, count <= cap, health record carries class + next-retry; auth-failure and restart-during-wait cases pass.

## T13 — recon provenance schema + run summary (effort M, deps none) [Wave B]

- Current: `recon_observations` columns are only `id, target_id, module, observation_type, value, confidence, raw_json, first_seen_at, last_seen_at, value_hash` — no provenance (source/run-ts/method/scope label). Dec-15 enrichment already puts `platform`/`platform_user_id` in `raw_json`/scope (verified 100%/62.6% coverage post-fix, 2026-12-16).
- First slice: migration adding provenance columns (source, run_at, method, evidence_ref, scope_label) with backfill = `unknown` for old rows; writers in `src/recon_spiderfoot_service.py` + `src/collectors/exposure/` populate them; run summary (per-module succeeded/failed/skipped) emitted at run end. Metered-API modules stay disabled-by-default and labeled.
- Files: new migration under `src/db/migrations/`, `src/recon_spiderfoot_service.py`, `src/collectors/exposure/`, `tests/test_recon.py`.
- Acceptance (ticket): offline fixture (1 ok / 1 failed / 1 skipped) -> provenance on 100% of new results, summary counts match; missing-URL and cross-source-duplicate cases handled.

## T15 — media-vault integrity sweep, report-only (effort S–M, deps none) [Wave B]

- Current: `src/core/media_sidecar_repair.py` exists (repair tool, operator-invoked); no read-only sweep. Vault media lives on the 3.7T `/media` exfat drive (472G free at spec time).
- First slice: new `src/core/vault_sweep.py` comparing `media_items` path+sha256 vs vault bytes; report missing/orphan/corrupt counts + IDs. Zero writes (test asserts fixture tree hash unchanged).
- Acceptance (ticket): seeded corrupt/missing/orphan fixture -> exactly those IDs reported; zero-byte and hash-mismatch edges pass.
- Note: sweep over the full vault will be slow on exfat — report-only CLI with progress counts, no daemon.

## T08 — extension→bridge contract E2E seam (effort L, deps T07 done) [Wave C]

- Current: content.ts split done Dec-15 (dispatcher + shared + per-platform modules), so test-only hooks now land in the small shared/dispatcher modules, not a 6104-line monolith. Bridge is `src/bridges/browser_ingest/` (renamed from ig_ingest). No E2E harness exists.
- First slice: fixture page -> content script -> validated `:8765` bridge endpoint -> test DB, on-demand Playwright, no live accounts. Assertions: invalid message rejected, checkpoint survives SW restart (explicit partial state), retry dedupes stable IDs.
- Flags before touching production extension code: any test-only hook in `extension/src/` must be called out in the PR.
- Acceptance (ticket): E2E fails on each of the three violations independently; 100% of test messages schema-validated.

## T14 — backup verification + weekly isolated restore drill (effort M, deps none) [Wave C]

- Current: `scripts/pg_dump_backup.py` exists; no checksum/age record, no restore drill. Vault snapshot health already exposes count/last_backup/quality (usable as the vault half of the drill).
- First slice: backup run records checksum/size/age/completion (sidecar JSON next to the dump); drill script restores latest dump into an isolated temp DB (never prod), runs fixed smoke queries (schema version + row-count sanity), spot-checks referenced media files exist + vault metadata.
- Acceptance (ticket): drill passes only on restore-exit-0 + schema version + smoke + checksum match; corrupt-archive/missing-media/interrupted/low-disk fail loudly with recorded reason. Timing target <=60min, revise after first measured run and record the revision. Scheduling: one-shot script first; timer wiring only if the drill proves stable.

## T16 — per-feature success instrument in CI (effort S, deps T05) [Wave C]

- Current: `.github/workflows/python-ci.yml` runs the Python suite + frontend job; no per-file junitxml or per-feature rates.
- First slice: emit per-file junitxml in the Python CI job; mapping script under `scripts/` maps testpaths -> proposal categories A–D; publish per-feature pass/(pass+fail) summary artifact. Skipped reported separately, never as pass.
- Files: `.github/workflows/python-ci.yml`, `scripts/` mapping script, `tests/` for the mapper.
- Acceptance (ticket): fixture junitxml -> rates match hand-counted fixture; a real CI run shows the new summary step green.

## T18 — analyzer change-feed export seam (effort M, deps none) [Wave C]

- Current: `src/export/` does not exist. The Dec-15 analyzer contract proposal (resolve entities by `(platform, platform_user_id)` + create entities for genuinely new social_users) is written up in STATE; collector side now emits platform/puid at 100%/62.6% (2026-12-16). Consumer lives in unifiedanalyzer (separate repo) — out of scope here except the fixture replay test.
- First slice: versioned read-only JSONL export per table: PK + updated_at (+ tombstone for deletes), from existing `updated_at` columns; migration only if a ledger table proves necessary. Export lag as a report field.
- Files: new `src/export/analyzer_feed.py` (or `src/core/` if review rejects a new dir — flag in PR), migration only if needed, `tests/` export tests.
- Acceptance (ticket): fixture insert/update/delete -> exactly those PKs exported with tombstones; re-export dedupes to identical PK set; export lag measured on fixture <1h and stated as report field.

## T17 — cross-collector quota broker (effort M–L, deps T05) [Wave C]

- Current: no shared quota ledger; per-collector pacing is bespoke (GitHub token rotation, IG revisit budget hook from the content.ts split).
- First slice: in-process broker in `src/core/quota_broker.py` (per-platform token buckets, fake-clock friendly) consulted before fan-out; 429s classified by source into the ledger. Adopters: GitHub + Instagram first; more only if mechanical.
- Acceptance (ticket): bucket=2 fixture -> 3rd call deferred with recorded reason (not dropped, not silently retried); mid-run token rotation + clock-skew cases pass.

## T09 — extraction-pattern measurement + one-source streaming spike (effort M, deps T05) [Wave C]

- Current: no measurement harness; YouTube (yt-dlp + deno EJS) and TikTok media paths are the candidate spikes.
- First slice: measurement script under `scripts/` capturing per-source MiB/bytes/temp-disk on a small permitted fixture set; then spike streaming on ONE source chosen by the measurement (state choice in PR). GPL-2.0 gallery-dl = patterns only, no code copy.
- Acceptance (ticket): two deterministic fixture runs -> identical normalized metadata + hashes, bounded temp bytes, before/after MiB table; "keep current" no-op is a valid documented outcome (adopt only if spike passes).

## T19 — single-runtime consolidation SPIKE, no cutover (effort L, deps T01/T06 done; T02 open — caps+guard pending; needs T04, T15) [Wave C, last]

- Current: profile probes already consolidated into `collector_profiles` (T06); the remaining split is the per-source native collectors. `collector_profiles` pause incident (2026-12-15/16) is direct evidence for stall-isolation measurement design.
- Spec: parallel-run probes + website/search in one supervised process with per-source sub-process isolation, fixture/staging targets only, 7 days. Measure RSS, stall isolation (kill one source -> siblings unaffected), freshness vs baseline, DB conn count.
- Go/no-go thresholds (ticket): freshness within 10% of baseline, peak conns <100, stall isolation proven. NO-GO is a successful outcome (stay split, record why). Production compose unchanged by this ticket; cutover, if GO, gets its own spec.
