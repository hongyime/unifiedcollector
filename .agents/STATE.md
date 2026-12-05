# CURRENT TASK (2026-12-05): Fix all masked secondary-feed failures

Full brief: `.agents/handoffs/2026-12-05-masked-feed-triage.md`. All fixes
below are committed to main and deployed (containers restarted / extension
reloaded the same day). Earlier fixes of this pass are in JOURNAL.md.

LIVE-VERIFIED 2026-12-05: youtube_transcripts + youtube_comments,
strava_activity_comments, snapchat_spotlights, instagram_comments,
tiktok_comments (first ever), snapchat media in vault (first ever),
telegram_message_locations (8 pending rows extracted), bluesky receipt.

DEPLOYED, waiting for first live rows (check these next):
- IG stories/highlights/profiles: REST web_profile_info, feed/user,
  highlights_tray, usertags now 404 and reels_media 500 for this session.
  Extension uses the web app's persisted GraphQL queries (doc ids in
  `IG_GQL` in content.ts; if IG rotates them the REST fallback runs and
  the error is logged). Revisits now yield every other cycle.
- facebook_profiles: resident tab walks one discovered person per 4 feed
  cycles (bridge `getTargets` platform=facebook), then returns to feed.
- x_profiles: on a claimed profile target page a NEW media revisit can no
  longer navigate away before the scrape.
- telegram invite visits / auto-join: join queue now re-runs every 30 min
  (was startup-only; link_approvals had 0 telegram rows ever).
- youtube video downloads: anonymous first, merged-format fallback.
- youtube_channels new-channel discovery: should revive via comment authors.

BLOCKED / BY DESIGN (need Bryan if wanted):
- strava_segments: needs Strava API app creds (STRAVA_CLIENT_ID/SECRET/
  REFRESH_TOKEN); web segment efforts are restricted for this
  non-subscriber account and its starred list is empty.
- TikTok DMs: DM capture retired + purged at operator request 2026-11-05.
- IG tagged posts: usertags REST is 404; no GraphQL replacement wired yet.
- whatsapp: SC-4 QR re-pair (operator action).

Older 2026-12-03 state (platform restoration, extension hazards, vault-path
flag, operator pause/resume, login verification method) moved to
`.agents/handoffs/2026-12-03-state-archive.md`.
