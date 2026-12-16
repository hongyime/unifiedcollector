# Single-runtime consolidation spike — gate report (T19)

Production compose unchanged by this spike. Short-probe harness only:
the ticket's 7-day parallel run (freshness within 10% of baseline,
peak conns < 100) is time-gated beyond one session and is NOT claimed.

Baseline (current split, docker stats): 640.7 MiB across 3 containers

| container | mem MiB |
|---|---|
| unifiedcollector_collector_profiles | 251.4 |
| unifiedcollector_collector_website | 197.9 |
| unifiedcollector_collector_search | 191.4 |

Spike probe: children RSS 32.2 MiB; victim `profiles-fixture` stopped=True; survivors continued={'website-fixture': True, 'search-fixture': True}

## Thresholds

| threshold | status | detail |
|---|---|---|
| freshness_within_10pct | not_measured | requires the 7-day parallel run; short probe cannot measure freshness |
| peak_conns_lt_100 | not_measured | requires the 7-day parallel run under real targets |
| stall_isolation | pass | victim=profiles-fixture continued={'website-fixture': True, 'search-fixture': True} |

## Verdict

**NO-GO for cutover yet** — stall isolation holds in the short probe, but
freshness and connection-count thresholds require the 7-day parallel run
with fixture/staging targets. Re-run this harness under the 7-day protocol
before any consolidation decision; a GO would still need its own spec.
