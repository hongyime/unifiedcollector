# unifiedcollector competitive-upgrade proposal — 2026-12-13

Research + proposal only. No application code was edited for this task.

- Home: this repo/machine (`prawn-3410`, 31 GiB RAM, 8 cores, 444G disk 62% used).
- External research engine: Cairn/ThePrawnResearch on Prawn-E14, project `proj_002`
  ("unifiedcollector competitive-upgrade research 2026-12-13", created 2026-12-13T05:47Z,
  completed after one completeness reopen). Raw harvest (timeline export):
  E14 `docs/research/02-unifiedcollector-cairn-harvest-2026-12-13.md` (42,293 bytes,
  verified byte-identical on E14 and home); home copy
  `docs/research/02-unifiedcollector-cairn-harvest-2026-12-13.md`.
- First Cairn completion was a 389-char summary-only fact (`f001`) claiming 12 blocks
  existed; the single allowed reopen produced the real blocks (`f003`, `f004`). That
  sequence is why Phase 1C re-grounding below is mandatory reading, not decoration.
- Competitors auto-picked per category by Cairn (3–5 local-first/OSS each), then
  locally re-verified (Appendix A).

## 1. Baseline

**Stack.** Read-only ingestion of 14+ platforms into one PostgreSQL 16 (pgvector)
+ filesystem media vault; 35-container Docker Compose stack; downstream
`unifiedanalyzer` is a separate repo. 292 Python files under `src/`, 254 test files.
God files: `extension/src/content.ts` 6,104L, `src/collectors/telegram/collector.py`
5,430L, strava 4,804L, instagram 4,742L, youtube 4,431L,
`src/dashboard/api/_shared.py` 3,856L.

**Machine/memory constraints.** One host, 31 GiB RAM. Compose `mem_limit`s were tuned
for a ~7.7 GiB host (`docker/docker-compose.yml:380`), so limits are
conservative-isolation, not host-fit: sampled 2026-12-13, Postgres 2.30 GiB / 4 GiB cap
(hottest resource), Pinterest 456 MiB / 512 MiB cap at instant sample, Instagram
6.7 MiB / 1 GiB (idle between cycles). Live DB connections at harvest time:
**62 / 200** (`SHOW max_connections` = 200, `docker/postgres/postgres.conf:6`;
snapshot measured locally for this proposal — peak still unmeasured).

**Top errors/bottlenecks (logs + STATE rounds 5–9, Dec 2026).**
1. *Masked secondary-feed failures* — the recurring pattern: primary feed healthy,
   secondary (transcripts, comments, segments, `tagged_in`, message locations) dead.
   Each round was fixed same-day reactively; there is no per-subfeed SLO/alert.
2. Operator-blocked: WhatsApp QR re-pair pending since 2026-11-09 (bridges
   `awaiting_scan`, 408 websocket-closed in logs); YouTube SID cookie re-login
   (transcript bot-wall since 2026-12-10).
3. Burst noise: GitHub API transport `ConnectTimeout` WARNING bursts (178 err-ish
   lines/24h, retrying, containers stay healthy); Telegram `source_health` heartbeat
   timeouts intermittent under bursts; X server-side `try_again` throttling.
4. Structural estimates never measured: theoretical DB pool demand 220–250 vs ceiling
   200 (`docs/architecture.md:234`); five 192 MiB profile-only containers vs one
   runner process that "still runs all five" when `PROFILE_ONLY_SOURCE` is unset
   (`src/collectors/profile_only_runner.py:4`).

**Test & eval surface.** Full suite locally 2026-12-13: `pytest tests/ -q` exit 0,
0 failures (≈2,840 passed / 24 skipped by progress-dot count; pytest's count line is
suppressed by config — method noted, not hidden). Python CI green 2026-12-13T01:36Z
(one of 8 sampled workflows, all success). Test-function counts (grep `def test_`):
collectors 1,054; core 627; dashboard 199; tools 174; bridges 145; notifications 139;
extension 79; recon root suites ≈127; scheduler 23; db 2 (+ CI schema verifier).
Missing seams: no time-weighted uptime sampler, no per-feature success instrument,
frontend = AppShell render only (2/2), no WhatsApp-bridge unit suite, no automated
live RabbitMQ+Chrome E2E.

### Phase 0 feature table (checklist — every category below maps to it)

Math: **Uptime** = healthy-observed / observed window. No sampler exists ⇒
time-weighted uptime is *unknown – Needs Seam* for every row; substitute = snapshot
2026-12-13 35/35 containers `(healthy)`, window per container since `State.StartedAt`
(oldest 2026-12-03 ≈ 9.8d; restarts in window: spiderfoot 2, control_executor 2,
website 1, rest 0 sampled). **Success rate** = passing/(passing+failing); system row =
full-suite pass (100% of non-skipped, above); per-feature rates are *not instrumented
– Needs Seam* (seam: per-file junitxml in CI mapped testpath→feature).

| Category | Feature | Evidence (paths) | Uptime | Success rate |
|---|---|---|---|---|
| A Headless/API | GitHub | `src/collectors/github/__init__.py` | snap-healthy; TW unknown–Seam | in exit-0 suite; per-feature Seam |
| A | YouTube | `src/collectors/youtube/__init__.py` | snap-healthy; cap raised 384m→1536m after 886k hits | same; transcript bot-wall = operator cookie |
| A | Strava | `src/collectors/strava/__init__.py` | snap-healthy | same |
| A | Search | `src/collectors/search/__init__.py` | snap-healthy | same |
| A | Website | `src/collectors/website/__init__.py` | snap-healthy, 1 restart | same |
| A | TikTok headless | `src/collectors/tiktok/__init__.py` | snap-healthy | same (gallery-dl streaming already) |
| A | Lemon8 | `src/collectors/lemon8/__init__.py` | snap-healthy | same |
| A | Instagram headless | `src/collectors/instagram/__init__.py` | snap-healthy, idle-sampled | same |
| B Browser | MV3 extension | `extension/src/content.ts`, `background.ts`, `inject.ts` | host Chrome; live-verified to 2026-12-12 | 79 extension tests in suite |
| B | Ingest bridge (`ig_ingest`) | `src/bridges/ig_ingest/_posts.py:28` `_save_posts` | snap-healthy (130MiB/2GiB) | 145 bridge tests |
| B | Native Playwright scrape | `src/collectors/native_platform_scrape.py` | per-caller containers | in suite |
| B | Profile-only probes ×5 | `src/collectors/profile_only_runner.py`, `src/core/profile_only_collector.py:142` | snap-healthy ×5; Pinterest near cap | in suite; failures often target anti-bot |
| C Messaging/Recon | Telegram | `src/collectors/telegram/collector.py` | snap-healthy (234MiB/384MiB) | in suite; 1 unawaited-coroutine RuntimeWarning |
| C | WhatsApp Baileys×2+RabbitMQ | `src/bridges/whatsapp/`, `src/collectors/whatsapp/__init__.py` | healthy containers, `awaiting_scan` since 2026-11-09 | CI build/fixtures; no unit suite |
| C | Beeper/Matrix | `src/collectors/beeper/__init__.py` | snap-healthy | in suite |
| C | Recon SpiderFoot/Maigret/GHunt + Exposure | `src/recon_spiderfoot_service.py`, `src/collectors/exposure/` | snap-healthy, 2 restarts; idle by design (allowlist empty) | ≈127 recon tests |
| D Core/Ops | Postgres + 133 migrations | `src/db/migrations/`, `src/db/migrate.py` | snap-healthy; 62/200 conns snapshot | db 2 + CI clean-boot verifier |
| D | Media vault/sidecars | `src/core/media_sidecar_repair.py` (2,279L) | filesystem; host disk 62% | core 627 |
| D | Scheduler / Watchdog | `src/scheduler/`, `src/watchdog/freshness.py` | snap-healthy; watchdog longest window ≈9.8d | 23 / ≈43 |
| D | Dashboard :8700 | `src/dashboard/api/_shared.py`, frontend | snap-healthy | 199; FE AppShell-only |
| D | Cookie vault CDP | `src/tools/browser_cookie_vault.py` | snap-healthy | tools 174 |
| D | Backup (host pg_dump) | `scripts/pg_dump_backup.py` | host-scheduled; uptime Seam | CI verifier |
| D | Realtime alerts | `src/notifications/collector_bot.py` | snap-healthy | 139 |
| D | CI (21 workflows) | `.github/workflows/` | runs 2026-12-13T01:36Z all success (8 sampled) | system pass (above) |
| D | Read-only invariant | `tests/test_readonly_guard.py`, `ReadOnlyTelegramClient` | static | passing |

Coverage honesty: Beeper, Search/Website, Lemon8, PayPal-probe and Exposure have no
dedicated Cairn block; they are covered only by umbrella items A1/A2/C3. Marked thin,
not padded.

## 2. Per-category upgrades

### Category A — Headless/API collectors

| Tag | Improvement | Evidence | Baseline→Target | Cost/API | Machine fit | Effort/Testability |
|---|---|---|---|---|---|---|
| Fix/Log (A1) | Per-subfeed outcome records (primary vs transcripts/comments/…) | STATE R5–R9 masked failures; yt-dlp repo (200, 2026-12-13) | no measure → 100% feeds recorded; alert <95% success/24h | $0 existing DB/logs | +20–60MiB est., no container | seam-light; fixture test immediate |
| Competitive (A2) | Borrow yt-dlp/gallery-dl/Scrapy extractor+streaming patterns; measure first | URLs 200; licenses re-verified App.A | unmeasured → identical normalized metadata on replay; per-source MiB recorded | $0; gallery-dl GPL-2.0 (no code copy w/o review) | 50–250MiB transient est. | measure-first; adapter tests |

**A1 Detect secondary-feed failures at the source level.**
Improvement: every run records per-feed success/empty/failure separately so a
YouTube run with good metadata + blocked transcripts reads *partial*, never complete.
Baseline→Target: no per-feed measure → 100% configured feeds recorded per run;
<95% 24h success alert; 7-day baseline before per-source thresholds.
*Human Eval:* fixture run (primary OK, transcript bot-wall) — pass iff run shows
partial, names transcript feed failed. *Agent Eval:* same fixture asserts separate
primary-success/transcript-failure statuses and no overall-complete status.
*Test Plan:* unit tests at result aggregation + YouTube feed boundary
(`src/collectors/youtube/__init__.py`); edge: valid zero-item feed, timeout, auth
rejection. (Cairn left paths as Needs Seam; paths here filled locally.)
Trap: **Do Not Build:** a universal anti-bot/proxy-rotation service — fix per-feed
status, backoff, supported sessions instead.

**A2 Reuse mature extraction patterns, keep streaming.**
Targets: no new long-lived containers; media streamed/bounded; replay fixture →
identical normalized metadata + hashes; record MiB/bytes before-after.
*Human Eval:* fixed permitted fixture set, metadata compatible, no unbounded staging.
*Agent Eval:* run fixture twice → identical metadata, bounded temp bytes, matching hashes.
*Test Plan:* measure current memory/disk on small fixtures first; adapter tests at
source→vault boundary; edge: interrupted transfer, duplicate media, HTTP 429.
Competitors A: yt-dlp (Unlicense, $0, strong extractor/plugin patterns — not a schema
replacement), gallery-dl (GPL-2.0, $0, media streaming ref — GPL review before reuse),
Scrapy (BSD-3, $0, Website/Search patterns — not for authenticated social APIs).

### Category B — Browser extension, bridge, probes

| Tag | Improvement | Evidence | Baseline→Target | Cost/API | Machine fit | Effort/Testability |
|---|---|---|---|---|---|---|
| Streamline (B1) | Run 5 probes in existing runner; batch bridge author resolution | `profile_only_runner.py:4`; `_posts.py:28` sequential loop verified locally | 5×192MiB → 1×192MiB runner; 1 lookup/post → ≤1 batch/page | $0 | frees ≤768MiB reserved | low; fixtures exist |
| Fix/Log (B2) | Local fixture→extension→:8765 bridge contract E2E + lifecycle checkpoints | Chrome MV3 docs 200; Playwright pkg 1.67.0-next verified | no live E2E seam → 1 deterministic smoke/contract, 100% schema-validated | $0 local Chromium on-demand | 500–1,200MiB transient test-only | seam-first build |

**B1 Consolidate probes + batch bridge persistence.** Locally verified: runner runs
all five sources in one process when `PROFILE_ONLY_SOURCE` unset; `_save_posts`
loops per post with per-post author INSERT…RETURNING. *Human Eval:* before/after
probe outputs identical, failures isolated per source, DB counts match.
*Agent Eval:* 5 probe fixtures → 5 distinct outcomes from one invocation; N posts with
repeated authors → author-lookup queries ≤ batch count, keys equal sequential baseline.
*Test Plan:* measure per-container RSS + query counts first; runner test (1 failing +
4 succeeding probes), bridge tests (repeated authors, duplicates, partial batch).
Trap (B): **Do Not Build:** a remote browser farm — batch, consolidate, test locally first.

**B2 Extension/bridge contract seam.** Smallest seam: fixture page → content script →
validated bridge endpoint → test DB; restart/disconnect must yield explicit partial
state, retry must not duplicate stable IDs. *Human Eval:* forced SW restart shows
recoverable partial. *Agent Eval:* E2E fails if invalid message accepted, checkpoint
lost, or retry duplicates. *Test Plan:* Playwright (Apache-2.0, $0; on-demand
500–1,200MiB transient, outside always-on stack) local only; no live accounts in CI.
Competitors B: Playwright ($0, best fit), Selenium (Apache-2.0, $0, more machinery),
Chrome MV3 docs (platform guidance, not a harness).

### Category C — Messaging + recon

| Tag | Improvement | Evidence | Baseline→Target | Cost/API | Machine fit | Effort/Testability |
|---|---|---|---|---|---|---|
| Fix/Log (C1) | Telegram flood-wait as explicit classified state | Telethon 1.45.0 docs 200 (`FloodWaitError.seconds` verified on page) | intermittent heartbeat timeouts → 0 retries before server wait; 100% retryable classified w/ next-retry | $0 Telethon kept | +0–32MiB est. | unit-testable now |
| Fix/Log (C2) | WhatsApp pairing/reconnect lifecycle states + stale-pair alert | Baileys repo 200 (license unverified, App.A); local 408 logs | pending >1mo, silent-healthy → pairing-required visible ≤2min, 100% closes recorded | $0 Baileys; official API = paid, rejected | +16–48MiB est. | needs bridge test seam first |
| Competitive (C3) | Recon provenance: source+run+scope on every finding, module summary | SpiderFoot 25.5k/MIT verified; Maigret 41.9k/MIT verified locally | no provenance baseline → 100% findings attributed; summary all modules | $0 core; metered modules stay disabled/opt-in | +0–64MiB est. | schema+fixture first |

*C1 Human:* burst run dashboard distinguishes delayed/unauthorized/healthy, next-retry
matches recorded wait. *Agent:* mocked FloodWait → no early retry, cap respected,
health record classified. *Test:* `src/collectors/telegram/collector.py` retry unit
tests; edge wait>window, auth failure, restart-during-wait.
*C2 Human:* forced disconnect reads "pairing required/reconnecting + last-connected",
never implies current collection. *Agent:* fake 408 → health=disconnected,
pairing-required emitted, no success recorded. *Test:* build bridge unit seam first
(close/reconnect/stale/re-pair, no live account).
*C3 Human:* sample findings traceable to source+time+scope; failed/skipped modules visible.
*Agent:* fixture (1 ok/1 fail/1 skip) → provenance on all, counts match.
*Test:* normalized recon-run schema + offline fixtures; edge missing URL, cross-source
duplicate, timeout, disabled module. No real-person targets in tests.
Trap (C): **Do Not Build:** more identity-enumeration modules or autonomous discovery —
make existing runs scoped, attributable, measurable first.

### Category D — Platform core + ops

| Tag | Improvement | Evidence | Baseline→Target | Cost/API | Machine fit | Effort/Testability |
|---|---|---|---|---|---|---|
| Fix/Log (D1) | Measured DB connection budget + guardrail | `postgres.conf:6`=200; local snapshot 62/200; PG16 docs 200 | est. 220–250 unmeasured → peak <160/200 over 24h representative run | $0 tune-in-place; PgBouncer later only if measured | +0 now; PgBouncer 32–128MiB est. if justified | measure today; config test |
| Competitive (D2) | Verifiable backup: checksum/age + weekly isolated restore drill incl. vault refs | `scripts/pg_dump_backup.py`; PG16 pg_dump docs 200 | job exists, restore unproven → weekly drill ≤60min, 100% artifacts checksummed | $0 local; off-host storage optional/flagged | 256–768MiB transient one-shot est. | drill script + smoke queries |
| Net-New (D3) | 60s health sampler + source last-success → real uptime % | snapshot-only today; Compose healthcheck docs 200 | no history → 30d samples, ≥99% retained, per-service uptime+restart rate | $0 in existing process; Prometheus optional later | +16–64MiB est. | pure calc + schema tests |

*D1 Human:* per-service chart + budget (Σ caps + reserve ≤160), owner per pool.
*Agent:* inventory assertion Σ pool maxima + reserve ≤160, no uncapped service.
*Test:* baseline `pg_stat_activity` + config inventory (snapshot taken in this
research: 62/200); edge migration conn, restart storm, long txn. PgBouncer: only if
peak measurement demands it (compat cost stated).
*D2 Human:* isolated restore passes schema/row/media spot-checks; duration+checksum match report.
*Agent:* drill passes only if restore exit 0 + schema version + fixed assertions + checksum.
*Test:* corrupt archive, missing media, interrupted restore, low disk.
*D3 Human:* stopped test service appears as outage in right window; freshness ≠ downtime.
*Agent:* canned sample sequence → exact uptime/coverage/restart math; gaps = unknown.
*Test:* pure-function uptime calc; edge clock gaps, recreation, unknown state, sampler restart.
Trap (D): **Do Not Build:** a monitoring platform (or backup replacement) before the
bounded local seams above are measured.

## 3. Net-new categories + 10x bet (locally grounded; Cairn supplied none beyond D3)

**N1 [Net-New] Vault integrity sweep.** Evidence: `src/core/media_sidecar_repair.py`
(2,279L) exists because drift happens; disk is the growth constraint (62% used).
Proposal: scheduled read-only sweep verifying DB `media_items` path+sha256 vs vault
bytes, reporting missing/orphan/corrupt counts (no auto-delete). Baseline→Target:
unknown drift → weekly sweep, 100% items checked, report-only. *Human:* sampled
repairs traceable. *Agent:* seeded corrupt/missing fixture → sweep reports exactly
those IDs, deletes nothing. *Test:* fixture vault dir + test DB rows; edge zero-byte,
hash mismatch, orphan file. $0, +0 containers (one-shot job).

**N2 [Net-New] Analyzer export seam.** Evidence: `docs/architecture.md:213` — no
exporter exists; collector optionally pulls Analyzer hints via `ANALYZER_DATABASE_URL`
(one-way door today). Proposal: versioned, read-only change-feed export (append-only
JSONL/Parquet of row PKs+updated_at per table) the analyzer can consume/replay.
Baseline→Target: none → export lag <1h in drill, replay idempotent (same PK set).
*Human:* contract doc + sample replay counts match DB. *Agent:* fixture inserts →
export contains exactly those PKs, re-export dedupes. *Test:* temp DB + export dir;
edge delete tombstones, backfill burst. $0; explicitly NOT Supabase (aspirational node).

**N3 [Net-New] Cross-collector quota broker.** Evidence: per-source caps and manual
token rotation are scattered (GitHub ~270/5,000 calls/h/token at R6; IG WallError
gating; shared_social lock exists for 3 sources only). Proposal: one local quota
ledger (tokens/buckets per platform) consulted before fan-out. Baseline: per-source
ad-hoc → 100% outbound API calls decrement a visible bucket; 429s classified by source.
*Human:* dashboard shows remaining quota per source during a run. *Agent:* fixture
bucket=2, 3 calls → 3rd deferred with reason, none dropped silently. *Test:* fake
clock + fake transport; edge token rotation mid-run, clock skew. $0, in-process.

**X1 [10x Bet] One adaptive collector runtime instead of 35 containers.**
Evidence: profile-only precedent (5-in-1 runner already supported); mem limits tuned
for 7.7 GiB on a 31 GiB host; pool-budget sprawl is per-process (35 pools).
Proposal (spike-gated): consolidate profile probes + low-rate collectors into one
supervised runtime with per-source sub-process isolation and one shared pool budget;
keep heavy/browser/media services separate. Spike first: 2-week parallel run of the
5 probes + website/search in one process measuring RSS, stall isolation, pool count.
Baseline→Target: 35 containers → ≤28 with equal freshness (source last-success within
10% of baseline over 7d), DB conns <100 peak. Trade-offs: blast radius grows (one
process, many sources — mitigated by sub-process isolation); a hung source can starve
siblings (mitigated by watchdog per-source deadlines, already the pattern); migration
effort is the cost. *Human:* stall-injection drill — kill one source, others unaffected.
*Agent:* spike report asserts RSS/pool/freshness numbers vs thresholds; fail = stay split.
*Test Plan:* spike harness only; no production cutover in the spike. This is the sole
heavy item; everything else fits current containers.

## 4. Master ledger

**Do Now ($0, low effort, testable)**
- B1 probes consolidation + bridge batching (≤768MiB reserved freed; query-count test).
- D1 measure-then-cap pools (snapshot already 62/200; inventory test ≤160).
- D3 health sampler inside existing watchdog/control process (pure-calc tests).
- A1 per-subfeed outcomes (fixture partial-status test) — small in-process counters.

**Do Next**
- D2 weekly restore drill incl. vault refs (one-shot job, smoke-query set).
- C1 Telegram classified retry states (mocked FloodWait tests).
- C2 WhatsApp lifecycle states + bridge test seam (no live account in tests).
- N1 vault integrity sweep (report-only first).

**Explore / 10x Bets**
- X1 single-runtime consolidation spike (gate: stall-isolation + freshness + pool numbers).
- N2 analyzer change-feed export (contract first, analyzer-side consumer separate repo).
- N3 quota broker (after A1 outcome records exist to feed it).

**Missing Eval Prerequisites (build seam before judging)**
- Per-feature success instrument (CI junitxml → feature map) — blocks per-feature rates.
- Time-weighted uptime sampler (D3) — blocks any true uptime %.
- Live peak `pg_stat_activity` series — blocks D1 target-setting beyond snapshot.
- Extension↔bridge E2E fixture (B2) — blocks B claiming browser-path regressions caught.
- WhatsApp bridge unit seam (C2) — blocks C2 agent eval today.

**Do Not Copy / Delete or Merge Instead**
- Do not copy: hosted scraper/proxy-rotation services (A trap); remote browser farms
  (B trap); more recon enumeration modules (C trap); Prometheus/PgBouncer/restic/
  pgBackRest as *initial* moves (D items are measure-first; tools only if data demands).
- Delete/merge instead: 4 of 5 profile-only containers (B1); sequential `_save_posts`
  author loop → batched (B1, `_posts.py:28`); monolith `.env` once SEC-003 split is
  sole path (inventory first); `ig_ingest` name → `browser_ingest` rename when next
  touched (cosmetic, bundle with B1/B2, not standalone).

## Appendix A — Phase 1C re-grounding log (every Cairn claim checked locally, 2026-12-13)

- All 22 unique dated URLs in f003+f004 returned HTTP 200 on re-fetch.
- GitHub API spot-checks: gallery-dl 20,868★ GPL-2.0 ✓; Scrapy 65,877★ BSD-3 ✓;
  Playwright 102,406★ Apache-2.0 ✓ (`package.json` version `1.67.0-next` ✓);
  Selenium 34,660★ Apache-2.0 ✓; Baileys 11,948★ ✓ but **license "MIT" DISCARDED**
  (API license=null, raw `LICENSE` 404 → license unverified, treat as unknown);
  SpiderFoot 25,512★ MIT ✓; Restic 37,894★ BSD-2 ✓.
- **Corrected:** yt-dlp stars claimed ≈19.1k → actual **215,040** (Unlicense ✓).
  Direction of recommendation unchanged; number not used downstream.
- **Verified locally where worker left unverified:** Maigret 41,912★ MIT;
  Telethon stable docs 1.45.0 + `FloodWaitError` present on fetched page.
  PgBouncer license (ISC claim) remains *organizer-page only* — not asserted.
- Local paths filled for Cairn's "Needs Seam": `_save_posts`
  `src/bridges/ig_ingest/_posts.py:28` (per-post loop confirmed by reading);
  runner all-five claim `src/collectors/profile_only_runner.py:4`;
  `max_connections=200` `docker/postgres/postgres.conf:6` + live `SHOW` = 200,
  live `pg_stat_activity` count = **62** (snapshot, this research).
- RAM figures in Cairn blocks are planning estimates (worker says so); none are
  upstream benchmarks. They are carried as estimates with "measure first" tests.
- Thin/discarded: f001 summary-only completion (reopened once, per protocol);
  Beeper/Search/Website/Lemon8/PayPal/Exposure have umbrella coverage only;
  no 10x/Net-New category content beyond D3 arrived from Cairn — §3 is local.

## Appendix B — Provenance

Commands/artifacts: local pytest exit 0 (2026-12-13); `gh run list` 2026-12-13T01:36Z
all success sampled; docker snapshot 35/35 healthy; E14 verified by SSH+curl only
(`GET /projects` → `[]` pre-submit, POST → `proj_002`, reopen once, export timeline
42,293B → E14 `docs/research/02-…` + home `docs/research/02-…`). No Docker
build/pull/restart was run on E14. No secrets, credentials, raw logs, or host IPs
are included in this proposal (E14/3410 hostnames only).
