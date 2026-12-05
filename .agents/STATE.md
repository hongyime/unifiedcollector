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

ROUND 4 (2026-12-05 late), committed + deployed:
- FB walk: facebook.com evicts unknown localStorage keys, so the walk
  counter/seen-list kept resetting and every walk re-picked the same Page.
  Walk state now in chrome.storage.local; non-person handles are saved
  with is_person=false (drops them from the pool, keeps Page header data).
- X: profile header captured before the "Try again" recovery navigates.
  X itself throttles the account (try_again_empty_state on /home, then a
  server cooldown), so profile visits only happen between cooldowns.

LIVE: IG story/highlight/tagged/profile media, strava_segment_efforts from
the organic scrape (44/h), telegram auto-join (120 approvals),
facebook_profiles (7 in 45 min after the walk fix: 1 person, 6 Pages).
OPEN: x_profiles still 0. X tab only exists during its scheduler rotation
slot (last 11:32-13:34) and spent much of it in X's try_again cooldown;
next step is to check queued-profile visits during the next X slot.

BY DESIGN / OPERATOR: whatsapp QR re-pair (Bryan handling).

Older 2026-12-03 state (platform restoration, extension hazards, vault-path
flag, operator pause/resume, login verification method) moved to
`.agents/handoffs/2026-12-03-state-archive.md`.
