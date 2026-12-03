# 2026-12-03 collector triage — video stall, Pinterest/Threads/X/FB/IG

## Checklist

| # | Item | Status | Root cause | Fix |
|---|------|--------|-----------|-----|
| 1 | Serial claim gate | **FIXED + VERIFIED** | `NOT EXISTS (SELECT 1 FROM active)` allowed one claim per platform; one stuck claim froze it for claim_timeout=1800s | counting gate, env `BROWSER_MEDIA_REVISIT_MAX_CONCURRENT_CLAIMS` default 3 |
| 2 | IG queue clogged | **FIXED** | 1216 rows unservable (no post_url) + 456 retired at attempts=5 | parked / reset |
| 3 | Threads video dead | **FIXED** | 1293 retired + 1 stale claim blocking platform | reset + released; endpoint serves |
| 4 | X video dead | **FIXED + VERIFIED** | 2 retired rows | reset; live log shows `x · timeline · browser-upload 1/1 accepted` |
| 5 | TikTok http_403 | **ROOT-CAUSED, NOT FIXED** | Akamai rejects extension-origin fetch of `playAddr`; see below | needs main-world fetch (design below) |
| 6 | Facebook video | **ROOT-CAUSED, NOT FIXED** | FB uses MSE — no URL in DOM at all | needs main-world fetch + URL interception |
| 7 | Pinterest | PARTIAL | intermittent `public_target_redirected` | per-target triage, not a blanket fix |
| 8 | Metric honesty | FIXED | dedupe never bumps `collected_at` | read `browser_ingest_events`, not `max(collected_at)` |

## Item 1 — claim gate (done)
`src/bridges/ig_ingest/revisit.py`: `active` CTE now returns `count(*) AS live`
and the predicate is `(SELECT live FROM active) < $5`. Verified by 4 rapid
claims: 3 granted, 4th refused. Set
`BROWSER_MEDIA_REVISIT_MAX_CONCURRENT_CLAIMS=1` to restore old behaviour.
NOTE the TikTok-specific handler earlier in the same file still uses the serial
gate; only the multi-platform handler was changed.

## Item 5 — TikTok 403, what was actually established
- URL is NOT expired: `expire` param was 48h in the future.
- Page context fetch of the same URL: **HTTP 200**.
- Worker fetch, same URL/session: **403** with an Akamai "Access Denied" body
  (`Reference #18.xxx`).
- Tried and REJECTED as fixes: `credentials: omit`; fetch `referrer` option;
  declarativeNetRequest `modifyHeaders` setting Referer + removing Origin +
  `sec-fetch-site/mode/dest`. All still 403. The DNR permission was reverted —
  it is not in the shipped manifest.
- `Range: bytes=0-` returned 206, but only for a URL the page had already
  played, i.e. a Chrome HTTP cache hit. A cold `playAddr` URL still 403s. Live
  flow after the change still logs `browser-upload misses: {"http_403":1}`.
- The Range header was KEPT (correct for every CDN here, converts the
  cache-warm case) but it is NOT the fix. The code comment says so.

## Item 6 — Facebook video, what was established
- `harvestDom` (content.ts:3671) does collect video via
  `videoUrlsFromElement` (content.ts:826), which only accepts `^https?:` URLs.
- Live Facebook `<video>` element: `currentSrc`, `src`, `sources`, `poster` all
  EMPTY — Facebook plays through MSE, so no URL exists in the DOM. This is why
  zero FB video candidates have ever been queued. DOM scraping cannot fix it.
- `inject.ts` already hooks GraphQL and extracts media for X
  (`xMediaFromTweet`), but its Facebook branch (inject.ts:250) only reads
  engagement counts — no media.
- Could not capture FB video URLs to code against: 50s of scrolling produced
  0 graphql responses and 0 video requests. The FB tab is inert — worth its own
  look before building anything.

## Proposed fix for 5 + 6 (one design covers both)
Both reduce to: bytes are only obtainable in the page's own context.

Chain: `inject.ts` (main world, has real Referer/Sec-Fetch and page cache)
fetches the asset -> `window.postMessage` the Blob (structured-cloneable) ->
content script (isolated world) -> POST multipart to the bridge with
`X-UC-Bridge-Secret`.

Why this shape: the content script holds the bridge secret, the main world
never sees it, so a social page's own JS cannot reach the bridge. Rejected
alternative: let the page POST straight to the bridge with CORS allowlisting —
that would put the secret in page context.

Work required: main-world fetch handler + message protocol + size guard
(reuse `BROWSER_UPLOAD_MAX_BYTES`), plus for Facebook a URL source, which
still needs evidence capture.

## Applied changes
- `src/bridges/ig_ingest/revisit.py` — counting claim gate (bridge restarted).
- `extension/src/background/browser_upload.ts` — `Range: bytes=0-` + honest comment.
- Queue data repair 16:11; backup `/tmp/revisit_queue_backup_20261203_1611.sql` (18M).
- Released 3 operator test claims on instagram so the extension is not blocked.
