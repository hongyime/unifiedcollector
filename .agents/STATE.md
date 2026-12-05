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

WAITING FOR FIRST LIVE ROWS: IG story/highlight/profile/tagged media,
facebook_profiles, x_profiles, strava_segment_efforts from the normal page
scrape. LIVE: telegram auto-join (120 approvals, invite visits resumed).

BY DESIGN / OPERATOR: whatsapp QR re-pair (Bryan handling).

Older 2026-12-03 state (platform restoration, extension hazards, vault-path
flag, operator pause/resume, login verification method) moved to
`.agents/handoffs/2026-12-03-state-archive.md`.
