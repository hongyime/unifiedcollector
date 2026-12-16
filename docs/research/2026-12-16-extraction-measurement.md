# Extraction measurement + streaming spike (T09)

Fixture: deterministic pseudo-random payload served over loopback HTTP;
current = collector's yt-dlp download-to-temp path;
streamed = chunked HTTP download (64KiB reads, incremental write).
Peak RSS measured per worker subprocess (RUSAGE_SELF ru_maxrss).

- fixture size: 2097152 bytes
- fixture sha256: 1aeb01864ca110578d99b0ef60d5b77082009b4c8e6b4bed93f88370ae09c41c
- runs: 4 (2 per mode), distinct output hashes: 1

| mode | peak RSS MB (avg) | temp after (avg B) | seconds (avg) |
|---|---|---|---|
| current | 67.6 | 2097152 | 0.9 |
| streamed | 28.6 | 2097152 | 0.0 |

Verdict: ADOPT for the direct-media download stage: streamed path matches hashes with materially lower peak RSS. yt-dlp extraction is still required for platform page URLs (format selection/extractor logic); at this 2MiB fixture size much of the RSS delta is yt-dlp interpreter overhead, so treat the saving as a floor, not a proportion.

Per-run metrics:

```json
[
  {
    "mode": "current",
    "output_sha256": "1aeb01864ca110578d99b0ef60d5b77082009b4c8e6b4bed93f88370ae09c41c",
    "output_size": 2097152,
    "peak_rss_mb": 67.7,
    "seconds": 0.865,
    "temp_after_bytes": 2097152
  },
  {
    "mode": "streamed",
    "output_sha256": "1aeb01864ca110578d99b0ef60d5b77082009b4c8e6b4bed93f88370ae09c41c",
    "output_size": 2097152,
    "peak_rss_mb": 28.6,
    "seconds": 0.035,
    "temp_after_bytes": 2097152
  },
  {
    "mode": "current",
    "output_sha256": "1aeb01864ca110578d99b0ef60d5b77082009b4c8e6b4bed93f88370ae09c41c",
    "output_size": 2097152,
    "peak_rss_mb": 67.5,
    "seconds": 0.901,
    "temp_after_bytes": 2097152
  },
  {
    "mode": "streamed",
    "output_sha256": "1aeb01864ca110578d99b0ef60d5b77082009b4c8e6b4bed93f88370ae09c41c",
    "output_size": 2097152,
    "peak_rss_mb": 28.6,
    "seconds": 0.022,
    "temp_after_bytes": 2097152
  }
]
```
