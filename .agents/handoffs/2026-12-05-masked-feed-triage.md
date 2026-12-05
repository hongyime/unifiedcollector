# Handoff 2026-12-05 — Deep-scan & fix all masked secondary-feed failures

**Mission:** Every collector's PRIMARY feed is healthy, but several SECONDARY
sub-feeds are silently dead and were masked by the working primaries (the same
pattern that hid YouTube's enrichment for 6 weeks). Deep-scan, triage, and
**fix every one** — Bryan's directive: "all needs to be done", any order, leave
nothing out.

Target: production server (`dev-host-3.example`), repo `/home/bryan/Projects/unifiedcollector`,
branch `main`. ~35 docker containers `unifiedcollector_*`, Postgres in
`unifiedcollector_postgres` (user `collector`, db `unifiedcollector`).

## Standing rules (AGENTS.md — do not violate)
- Infra/security investigations are READ-ONLY unless Bryan explicitly authorizes a change.
- Never print or commit secrets/tokens, real IPs, or the real hostname. Scrub
  hostname → `dev-host-3.example` in any `.agents/` file; verify the STAGED blob.
- No temp artifacts/worktrees left behind. Clean `/tmp` test files in containers.
- Commits end with: `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`
- Shared-main: never clobber other agents' uncommitted work. `git pull` first.
- CONTAINER collectors deploy via `docker restart`; src is bind-mounted `../src:/app/src`.
- EXTENSION collectors deploy via `node extension/esbuild.config.mjs` + extension reload (CDP 9223/9224).

## ALREADY DONE this session (do NOT redo — verify only)
1. **`a4237e7e` perf(youtube): community ∥ enrichment.** The post-target tail
   now runs `_enrich_transcripts_and_comments` and `_community_pass` concurrently
   via `asyncio.gather` (src/collectors/youtube/__init__.py ~line 544). Community
   was gated behind the slow 429-throttled enrichment; no longer. Full suite green.
2. **YouTube 429 fixed via NordVPN split-tunnel (infra, Bryan-authorized).**
   Root cause: the box routes ALL egress through NordVPN (Singapore datacenter
   exit), and YouTube aggressively 429-throttles VPN/datacenter IPs — that is why
   youtube transcripts/comments/community died 2026-10-21. Fix: allowlisted
   Google's 131 published IPv4 ranges (from `https://www.gstatic.com/ipranges/goog.json`)
   via `nordvpn allowlist add subnet <cidr>`, so YouTube/googlevideo egress the
   box's physical residential ISP interface (clean IP) instead of the VPN exit.
   Verified: yt-dlp pulls subtitles with zero 429. **Tailscale/SSH/RDP unaffected**
   — `100.64.0.0/10` was already allowlisted and NordVPN killswitch is OFF, so
   the mesh never routes through the VPN. Reversible: `nordvpn allowlist remove subnet <cidr>`.
   Persisted in nordvpn config (survives reconnect). `nordvpn settings` should
   show ~132 allowlisted subnets.
   - **FIRST TASK for next session:** verify youtube enrichment actually resumes
     writing — expect fresh rows in `youtube_transcripts` and `youtube_comments`
     dated after 2026-12-05 within a cycle or two. If still empty after ~2 cycles,
     check `docker logs unifiedcollector_collector_youtube` for enrichment errors
     (the egress is fixed; any remaining failure is code/selection, not 429).

## Fine-comb method (re-run to audit freshness)
Script at `scratchpad/finecomb.sh` (this session) sweeps every content table,
auto-detects its collection-timestamp column, and reports newest + 24h/7d counts.
Core query per table:
```
SELECT to_char(max(<col>),'MM-DD HH24:MI'),
       count(*) FILTER (WHERE <col> > now()-interval '24 hours'),
       count(*) FILTER (WHERE <col> > now()-interval '7 days')
FROM <table>;
```
A feed is "masked-dead" when its primary sibling is fresh (24h>0) but it is 0/24h
(or 0 ever) without a legitimate no-data reason.

## WORKLIST — fix each (ordered by my recommendation; any order OK)

### 1. youtube transcripts + comments — VERIFY revival (should be fixed)
- Tables: `youtube_transcripts` (was dead 2026-10-21), `youtube_comments` (same).
- Action: confirm fresh rows post-2026-12-05 after the VPN fix + parallelism deploy.
  If not writing, dig enrichment code (`_enrich_transcripts_and_comments`), NOT the network.

### 2. strava_activity_comments — 0 rows ever (write-path bug or legit-few)
- Coded: `src/collectors/strava/__init__.py:3404` `_scrape_activity_page` returns
  `{"photos","kudos","comments","polyline","streams"}`. Kudos/photos/gps ARE fresh,
  so the scrape runs — but `strava_activity_comments` has 0 rows ever while
  `strava_activity_kudos` has 22k/7d.
- Triage: does the scraper actually PARSE comments and call an INSERT for
  `strava_activity_comments`? Compare the comment write-path to the kudos one
  (same function). Likely either (a) comments parsed but never inserted, or
  (b) Strava activity pages genuinely rarely have comments. Confirm which with a
  known-commented activity before concluding "legit".

### 3. snapchat highlights + spotlights — stale ~3 days (timeouts)
- Tables: `snapchat_highlights`, `snapchat_spotlights` (newest 2026-12-01);
  `snapchat_stories` is fresh (107/24h) via the feed path.
- Live cause: `docker logs unifiedcollector_collector_snapchat` shows
  `'error': 'public_request_timeout'` and `feed_error: 'connecttimeout'` on the
  per-profile native scrape (the path that populates highlights/spotlights).
  Spotlight GET returns 200 but `items: 0`.
- Triage: find the per-profile scrape timeout config in `src/collectors/snapchat/`
  and either raise the timeout, add retry/backoff, or fix whatever makes the
  authenticated/public profile request time out. Note: egress for Snapchat STILL
  goes through NordVPN (only Google ranges were allowlisted) — check whether the
  timeout is VPN-related (test the snapchat host reachability/latency) vs a
  genuine client-timeout that's too tight.

### 4. instagram_comments — dead since 2026-09-02 (extension→bridge)
- Writer: `src/bridges/ig_ingest/_posts.py` + `_capture.py`. IG is an EXTENSION
  collector — comments arrive via browser harvest → bridge → `_posts.py`.
- `instagram_posts` is fresh (78/24h) so the pipeline works for posts; comments
  specifically stopped 2026-09-02.
- Triage: does the extension still HARVEST IG comments (check `extension/src/`
  inject/content for IG comment extraction), and does `_posts.py` still parse +
  INSERT them? Something in the harvest or the bridge parse likely broke on an
  IG DOM/JSON change. Check bridge logs + a live IG post capture via CDP.

### 5. tiktok_comments — 0 rows ever (extension→bridge, maybe never wired)
- Writer referenced in `src/bridges/ig_ingest/_posts.py`. `tiktok_posts` fresh
  (220/24h) but `tiktok_comments` has never had a row.
- Triage: determine whether TikTok comment harvest is implemented at all in the
  extension (it may never have been wired, unlike IG). If unimplemented, decide
  with Bryan whether to build it or mark intentionally-empty. If wired, fix the
  harvest/parse path like IG.

### 6. telegram_message_locations — verify-only (likely legitimate no-data)
- Newest 2026-10-16, `telegram_messages` fresh. Probably "few messages carry
  geo", NOT a bug. Confirm by checking whether recent telegram messages include
  any `geo`/venue payloads; only dig if they do and locations still aren't stored.

### Also note (known, not in this worklist)
- `whatsapp_messages` dead 2026-12-03 = SC-4 bridge QR unpaired → Bryan's operator
  action (re-scan QR). Not a code fix.

## Verification / acceptance
- Re-run the fine-comb; every feed above (except intentional no-data/whatsapp)
  shows fresh rows (24h>0) dated after its fix.
- Each code fix: add/extend a focused test; `python3 -m pytest tests/ -q` green
  before commit. Deploy (container restart or extension rebuild+reload) and
  confirm LIVE rows, not just tests.
- Keep commits atomic per fix, conventional-commit style, push to `main`.

## Key tooling
- Postgres: `docker exec unifiedcollector_postgres psql -U collector -d unifiedcollector -tAc "..."`
- yt-dlp manual test: `docker exec unifiedcollector_collector_youtube yt-dlp ...`
- Logs: `docker logs --since 1h unifiedcollector_collector_<name>`
- Extension CDP: 9223 / 9224. Rebuild: `node extension/esbuild.config.mjs`.
- Compose single-service recreate: use `--no-deps --env-file .env` (plain
  `up --force-recreate <svc>` pulls in the postgres dependency chain and blips it).
