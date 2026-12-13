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
no hostnames/IPs/secrets; check_html passed). Next: execute T01 on Bryan's word.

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

ROUND 7 (2026-12-11, uncommitted working tree): Threads cadence up
(collection_schedules interval 6h->1h + browser rotation 30m->10m in live
common.env; runs 3/40min after, media uplift pending extension harvests).
Telegram health: pool 5->16 + health timeout 90s in compose, and worker
_mark_source_healthy is now bounded (30s) with the watchdog progress marker
advanced only on success — source_health telegram unstuck (10:42Z -> fresh);
intermittent single health-report timeouts remain under bursts. Pinterest
"0 media" was a drained pending queue (0 eligible), not a download bug;
native scrape failures are Playwright timeouts, now classified instead of
opaque "error". Airbnb now downloads listing photos + host avatars to
media_items (was URL-only); Bluesky now downloads profile avatars (draining
5,171 backlog at 10/cycle) + bounded author-feed post images (was
profile-only, zero media). Strava profile photos now backfilled for all
athletes (10,661 URLs were stored, none downloaded; 10/cycle via
download_media). Secondary-feed audit: youtube_transcripts dead since
2026-12-10 08:21Z — yt-dlp subtitle path now gets bot-wall/invalid-cookie
responses ("no VTT" was misleading at INFO); candidates also picked
<48h-old videos that rarely have captions yet. Code now marks those
failed/bot_wall_or_invalid_cookies at WARNING and requires >48h-old videos;
the underlying rotated YouTube SID needs a browser re-login (operator).
SpiderFoot idle is by design: RECON_ALLOWLIST empty, ALLOW_UNSCOPED=0, and
spider_queue/recon_targets have no pending work (3,006 blocked). Strava
verified: GPS streams, activity photos, kudos, comments, segments/efforts,
followers/following all fresh; profile photos were the one URL-only gap (now
fixed). WhatsApp still awaiting operator QR re-pair (both bridges
awaiting_scan, no media since 2026-11-09).

ROUND 8 (2026-12-11): Instagram tagged_in triage complete. Forward path
(already live from b49e2f04) verified on both GraphQL and REST paths:
217 rows / 16 tagged accounts / 95 taggers, all with platform_post_id,
0 duplicate triples. Fixes: self-pairs (tagger == tagged) now skipped in
extension addTaggedIn and save_ig_tagged_in (6 existing self-loop rows
deleted); rows missing tagger_user_id now dropped at ingest (NULL would
defeat the unique key). Backfill: new bounded PASS 3 sweep in the IG
cycle — 3 not-yet-deep-scanned tracked profiles/cycle, tagged-only (no
media re-download), resumable via chrome.storage.local cursor
(uc_ig_tagged_backfill_done, also marked by PASS 2 deep visits), same
15s pacing + WallError throttle as PASS 2. Backfill universe: 762
profiles have tagged media but only 16 accounts had pairs pre-sweep.

ROUND 9 (2026-12-12, committed + deployed): Extension CORS + tab
proliferation. Bridge sent no ACAO (allowlist unset) and TikTok/Meta CSP
+ Chrome LNA refuse page-context fetches to 127.0.0.1 before CORS;
isolated-world probes (CDP + scripting.executeScript) prove every
platform direct fetch fails (LocalNetworkAccessPermissionDenied / CSP).
Fix: bridge reflects https:// + chrome-extension:// origins and always
sends Allow-Private-Network (secret still gates all non-health routes,
live-verified 401); content fallback is SW-proxy-first everywhere (direct
= last resort only), removing console CORS/CSP errors. Dashboard :8700
CORS allows chrome-extension://[a-p]+ (preflight was 400; now 200+ACAO,
evil origins still rejected). Tabs: ungrouped tabs made the group hint
null and tabs.create spawn stray windows; canonicalScraperWindowId()
pins creation (incl. popup control tab) to the main CDP window. Live:
1 window, tabBudget ok:true violations:[], extension reloaded + tabs
hard-refreshed 6/6, control tab reopened after reload (Chrome closes
extension pages on reload). Agent rule: never create CDP pages/tabs
when testing (no /json/new, no MCP new_page on :9223) — attach to
existing targets/SW only; earlier accumulation was agent CDP/MCP pages
plus windowless tabs.create. chrome-daily-recycle.timer = backstop.
Tests: dashboard + bridge + extension pass (pytest exit 0).
Hook: scripts/hooks/pre-commit installed via core.hooksPath (executable
bit fixed in 6fc4b971) and extended to sync ALL version spots on bump
(manifest, inject.ts, package.json/lock, compose expected-version,
frozen compose hash, dist build); live bump to 1.23.130 done through it.

Older 2026-12-03 state (platform restoration, extension hazards, vault-path
flag, operator pause/resume, login verification method) moved to
`.agents/handoffs/2026-12-03-state-archive.md`.
