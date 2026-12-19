# Spec: Windows vault migration and analyzer runtime reduction

**Status:** DRAFT — specified, not started
**Date:** 2026-12-19
**Scope:** `unifiedcollector`, `unifiedanalyzer`, and the shared vault mount

## Decisions already made

- Windows access remains required. The rebuilt vault will be `exFAT`, label
  `UCVAULT`, with 32 KiB clusters and `noatime`.
- The approved staging volume is
  `/media/seagatefatblackNACC73PFdata/vault_stage`.
- Preserve only the vault's `unifiedcollector/` and `unifiedanalyzer/` trees.
  `.Trash-1000`, `.keepalive.log`, and `recovery/` are intentionally outside
  the preservation set and will be lost when the source is formatted.
- Bryan authorized the migration, including stopping remaining vault consumers.
  Do **not** start any service, worker, browser, database, or scheduler after
  the restore. They remain down until a separate explicit instruction.
- This document is the cross-repo source of truth; it authorizes planning only
  until its execution tickets are individually started.

## Evidence and conclusion

### Storage

| Observed item | Verified fact | Consequence |
|---|---|---|
| Source vault | `/dev/sdf2`, mounted at `/media/seagatefatgreenNADD046Gunified`, exFAT UUID `2C30-310F` | Reformat only after the mount and device identity gates pass. |
| Source allocation | 1 MiB filesystem fragment size; 3,584,695,468,032 bytes allocated of 4,000,558,612,480 | Small-file slack is a credible capacity problem. It is not evidence of a compute-speed problem. |
| Stage | exFAT, 128 KiB fragments, 3,673,706,070,016 bytes free | It has a measured 89 GB margin over the source's current allocated total, subject to the pre-copy projection gate. |
| Existing boot wiring | fstab UUID entry plus a bind mount from `.../unifiedcollector` to `/media/seagate-expansion/unifiedcollector` | The bind mount must be unmounted first and restored only after the new primary mount is verified. |

The proposed 1.5–2 TB post-format usage is a hypothesis, not a verified
result. The exact recovery is measurable after the staged copy and must not be
used as a go/no-go promise.

### Runtime

The analyzer's recorded completed incremental run took 9,302.4 seconds
(155.0 minutes) and its 71 phase durations summed to 9,301.1 seconds. That
proves this run was effectively serial rather than hidden work outside phase
timing. Its largest phases were:

| Phase | Latest duration | Share | Static evidence |
|---|---:|---:|---|
| `temporal_correlation` | 2,466.9 s / 41.1 min | 26.5% | `src/pipeline/temporal_correlation.py` loads all timeline events then considers pairs of active entities. There are 1,474,678 events and 10,794 entities; unconstrained all-pairs is 58,249,821 pairs. |
| `resolve_entities` | 1,313.0 s / 21.9 min | 14.1% | `src/pipeline/entity_resolver.py` has a nested singleton-name comparison loop. |
| `content_embedding` | 912.2 s / 15.2 min | 9.8% | `src/pipeline/timeline_embedder.py` caps each invocation at 5,000 items and `text_embedder.py` uses ONNX batches of 32. |
| `calibration_watchdog` | 666.6 s / 11.1 min | 7.2% | `identity_calibration.py` refits logistic regression once per label during leave-one-out validation; 3,603 labels existed, and unchanged data is revalidated each watchdog cycle. |
| `graph_analytics` | 480.1 s / 8.0 min | 5.2% | `graph_analytics.py` reads 1,358,919 relationships/15,217 nodes and persists one node at a time. |

Fourteen-day completion data also shows full runs averaging 3.16 hours and
incremental runs averaging 2.70 hours. The timing and code support targeted
phase improvements; they do not support a 10x end-to-end claim. Even a perfect
10x temporal speedup alone reduces the cited incremental run only from 155 to
118 minutes (about 1.31x). A realistic combined ceiling before measured
parallelism is roughly 1.5–3x; a 10x *phase* improvement is plausible only
for the temporal or graph persistence work after differential verification.

## Goals

1. Rebuild the Windows-readable vault without data loss in the two selected
   trees, retain a recoverable stage until two full comparisons pass, and leave
   all consumers stopped.
2. Reduce end-to-end analyzer time by eliminating exact-output algorithmic and
   database write inefficiencies first.
3. Preserve result semantics, data durability, external rate limits, failure
   reporting, phase timing, and audit observability.

## Non-goals

- Starting services after the migration, deploying code, or running a live
  performance benchmark in this work.
- Preserving non-selected vault-root entries.
- Enabling the collector's unused full-table `analyzer_feed` export, changing
  the durability-safe serialized WhatsApp archive writer, or converting the
  collector proximity snapshot to deltas without first measuring it.
- Adding unconstrained phase concurrency. A future DAG may be considered only
  after exact phase dependencies and resource caps are tested.

## Storage design and gates

### S1 — preflight and quiescence

1. Record `findmnt` for both the primary vault and its bind target, `lsblk` for
   `/dev/sdf2`, current UUID, stage free space, and the selected-tree counts
   and byte totals. Abort if the resolved source is not `/dev/sdf2` or if the
   stage projection cannot fit.
2. Stop every process with a vault mount or open file: analyzer API, face
   worker, analyzer scheduler if present, collector stack, and any direct
   vault user found by `lsof +f -- <mount>`. Leave Postgres alone because it is
   not on this vault. Confirm all intended consumers are stopped and no writer
   remains. Do not use a broad host shutdown.
3. Assert `vault_stage` is a fresh, empty directory. Do not remove an unknown
   existing stage; stop for operator review instead.

### S2 — selected-tree stage and proof

Copy only `unifiedcollector/` and `unifiedanalyzer/` with resumable rsync
metadata appropriate for exFAT (`-rlt`, with `--partial` and a captured log).
The copy must not delete or alter source files. Before any format, run a full
checksum dry-run in both selected trees:

```text
rsync -rltcni --delete --itemize-changes SOURCE/ STAGE/
```

It must report no changes. Compare path counts and logical byte totals as
supporting checks, but checksum equality is the destructive-operation gate.
Keep the source mounted and untouched until this gate passes.

### S3 — format, mount, and boot wiring

Unmount the bind target first, then the primary vault. Re-resolve the block
device immediately before formatting and require `/dev/sdf2`; no glob or
label-only targeting is allowed. Format with:

```text
mkfs.exfat -L UCVAULT -c 32K /dev/sdf2
```

Read the new UUID with `blkid`. Back up `/etc/fstab`, then edit exactly the
primary vault UUID line to use it and add `noatime`; preserve the existing bind
line. Do not use the malformed draft `sed` substitution. Validate fstab with
`findmnt --verify`, mount the primary target explicitly, verify label/UUID and
mount options, then restore and verify the bind mount.

### S4 — restore and final offline handoff

Copy the two selected trees from stage back to the new vault. Repeat the full
checksum dry-run with `--delete`; it must be empty. Retain `vault_stage` until
the operator accepts this result. Do not start services or delete the stage in
this plan. A later, separately authorized cleanup may delete it only after the
final proof is recorded.

## Runtime design

All optimizations require an offline fixture/baseline comparison before any
live run. Existing phase rows, error categories, run state transitions, and
duration metrics remain emitted.

### R1 — temporal correlation: highest expected impact

Replace the all-active-entity pairing path with lossless candidate generation
from the same temporal/day/hour membership predicates, then score only those
candidates. Preserve current relation types, thresholds, weights, metadata,
and delete/rebuild semantics. Bulk-load the resulting relation rows into a
temporary/staging table and perform set-based writes instead of one await per
edge where the current schema permits it.

Required proof: run baseline and candidate implementations on a frozen
database snapshot and compare a canonical ordered set of every emitted
`(relation type, source, target, weight, metadata)` tuple exactly. Also compare
zero-result and boundary-window fixtures. No approximate-neighbor or sampled
candidate logic is allowed.

Expected impact: 5–15x for this phase if the pair explosion is observed in the
benchmark; 25–50 minutes saved per comparable run. Confidence is high for the
inefficiency, medium for the exact multiplier until profiled.

### R2 — graph persistence: high-confidence database-write reduction

Keep the graph calculation and metadata identical. Replace per-node
select/insert/update persistence with a bounded staging/batch upsert in the
existing transaction model. Check row counts, keys, rank/score fields, and
metadata equality against the old writer.

Expected impact: 5–20x for the persistence-heavy phase, or roughly 6–12
minutes per run. Confidence: high for reduced round trips; medium for the
end-to-end multiplier.

### R3 — calibration watchdog cache: exact reuse, not a weaker validation

Persist the most recent leave-one-out result with a fingerprint of the complete
ordered label content and calibration-code/schema revision. On an identical
fingerprint, reuse the exact stored result and still emit the normal watchdog
status; any label content or relevant algorithm revision invalidates the cache.
Do not use label count alone. Store this in an explicit migration-backed table
or existing durable cache facility selected during implementation.

Expected impact: removes 5–16 minutes on unchanged-label cycles; effectively
near-zero for the validation itself after a cache hit. Confidence: high.

### R4 — entity resolver: characterize before changing candidate semantics

Benchmark the singleton-name loop by entity count, normalized-name buckets,
and scoring calls. Build an exact differential harness before selecting the
replacement. The likely direction is blocking only where the present fuzzy
predicate can possibly match and using the installed C-native scorer, but no
blocking rule is accepted unless it produces the identical merge/review
candidate set on the frozen corpus and adversarial name fixtures.

Expected impact: 2–8x for this phase, 10–20 minutes in comparable runs.
Confidence: medium; the current nested loop is proven, but its safe pruning
contract is not yet proven.

### R5 — embeddings: measured batch/write tuning

Benchmark supported ONNX batch sizes (32, 64, 128 unless memory evidence sets
a lower cap) and a bounded bulk persistence path. Keep the 5,000-item fairness
cap, input ordering, model, vector values, idempotency, and HNSW correctness.
Compare vector bytes/checksums and indexed row counts. Do not assume this
solves the 1.31m-item backlog; it only improves each bounded run.

Expected impact: 1.5–3x for this phase, roughly 5–10 minutes. Confidence:
medium.

### Deferred R6/R7 — collector integration and DAG parallelism

`account_proximity` currently copies a 537,737-row snapshot every 900 seconds.
First add/collect read-only timing, row-count, and I/O evidence; a delta or
tombstone contract is a separate design. The `analyzer_feed` exporter is not a
consumer path and must remain off.

The analyzer runner currently awaits secondary phases serially. Only after
R1–R5 and a fresh live baseline may a dependency-complete DAG be proposed,
with declared resource classes, connection/CPU/RAM caps, and cancellation/
observability tests. This is a possible 1.3–2x multiplier on the remaining
independent work, not a first change.

## Cross-cutting acceptance gates

| Gate | Pass condition |
|---|---|
| Storage safety | Device/mount identity logged; selected source equals stage and restored vault under full checksum dry-runs; stage retained; consumers remain stopped. |
| Windows compatibility | Rebuilt mount is exFAT, label `UCVAULT`, 32 KiB clusters, expected uid/gid masks and `noatime`; fstab and bind mount validate. |
| Runtime correctness | Canonical baseline/candidate outputs are exact where stated; migrations are reversible or have documented rollback; existing tests pass. |
| Durability and limits | No weakened transaction/error behavior, archive serialization, rate limits, or retries; bounded batch memory/connection use is measured. |
| Observability | Phase status/duration/error metrics and cache-hit or bulk-write counters make before/after comparisons possible. |

## Sequencing

Storage tickets S1–S5 are strictly ordered and do not require runtime-code
changes. Runtime tickets may be developed and offline-tested while services
are intentionally down, but no live validation or restart is implied. R1 and
R2 are the first implementation candidates after review; R3 can follow in
parallel at the code level; R4/R5 require their characterization gates. The
DAG work is deliberately last.
