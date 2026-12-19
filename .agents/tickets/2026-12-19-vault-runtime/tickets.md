# Tickets: vault migration and runtime reduction

Source: `spec.md` in this directory.
Status: DRAFT — no ticket has been started.
Global invariant: do not start a stopped service after the storage work; no
production mutation occurs before the applicable ticket is explicitly started.

## Dependency map

```text
S1 -> S2 -> S3 -> S4 -> S5 (offline handoff)
R1a -> R1b       R2        R3
R4a -> R4b       R5        R6 (measure only)
R1b,R2,R3,R4b,R5 + future live baseline -> R7 (future DAG proposal)
```

## S1: Vault preflight and quiesce

- Depends on: explicit start authorization for this ticket.
- Services/files: vault mount, bind mount, `/etc/fstab` read-only, collector
  and analyzer compose/service definitions.
- Do: record device/mount/UUID/free-space/count/byte evidence; prove stage
  capacity; identify all open vault users; stop only the approved vault
  consumers and verify no writer remains.
- Acceptance: source resolves to `/dev/sdf2`; stage is empty and projected to
  fit; bind and primary mounts are mapped; all vault users are stopped; Postgres
  remains untouched.
- Done when: the immutable preflight record exists and the services remain down.

## S2: Stage the two selected vault trees

- Depends on: S1.
- Services/files: the two selected vault trees and `vault_stage` only.
- Do: resumable, logged `rsync -rlt --partial` of `unifiedcollector/` and
  `unifiedanalyzer/`; do not copy root extras and do not mutate the source.
- Acceptance: rsync completes without source errors and reports destination
  byte/count totals for both trees.
- Done when: stage is complete and source remains mounted/intact for proof.

## S3: Prove staged copy before destructive work

- Depends on: S2.
- Services/files: selected source and staged trees, read-only.
- Do: run `rsync -rltcni --delete --itemize-changes` for each tree; record
  counts and logical sizes.
- Acceptance: both full checksum dry-runs are empty; any difference blocks the
  format and is resolved by a rerun/review.
- Done when: checksum evidence is recorded and the stage is retained.

## S4: Reformat, mount, and repair boot wiring

- Depends on: S3.
- Services/files: bind mount, `/dev/sdf2`, `/etc/fstab`, primary mount.
- Do: unmount bind then primary; re-assert device identity; format exFAT 32 KiB
  label `UCVAULT`; obtain new UUID; back up and exactly edit fstab; validate,
  mount, and restore bind mount.
- Acceptance: `findmnt --verify` succeeds; primary mount shows new UUID/label
  and `noatime`; bind target resolves to the new vault; no service starts.
- Done when: the empty rebuilt vault is correctly mounted and the stage still
  contains the verified source copy.

## S5: Restore, verify, and leave offline

- Depends on: S4.
- Services/files: stage and rebuilt selected vault trees.
- Do: copy both trees back, then run the same full checksum dry-runs with
  `--delete`; record capacity result and retain the stage.
- Acceptance: both comparisons are empty and selected tree counts match.
- Done when: final proof is recorded, stage remains available, and every
  stopped service remains stopped. Cleanup/restart are intentionally excluded.

## R1a: Temporal correlation exact-output characterization

- Depends on: none; services remain down.
- Files: `unifiedanalyzer/src/pipeline/temporal_correlation.py`, its existing
  tests/fixtures, and a frozen analysis snapshot fixture.
- Do: count active entities, candidate pairs, relation rows, query calls, and
  persistence round trips; add canonical output capture for all four relation
  types and boundary fixtures.
- Acceptance: baseline corpus and boundary fixtures produce a deterministic
  canonical relation set and a measurable candidate/persistence profile.
- Done when: an exact comparison harness exists; no algorithm changes yet.

## R1b: Temporal correlation lossless candidate and bulk-write rewrite

- Depends on: R1a.
- Files: `unifiedanalyzer/src/pipeline/temporal_correlation.py`, focused tests,
  and any existing migration/helper only if required by the chosen set-based
  write path.
- Do: generate only logically eligible candidates, retain current scoring, and
  batch persistence without changing relation semantics or transaction/error
  handling.
- Acceptance: canonical output equals baseline exactly; zero/boundary fixtures
  pass; candidate count and wall time improve; phase status/timing remain.
- Done when: focused tests and the analyzer suite relevant to the phase pass.

## R2: Batch graph analytics persistence

- Depends on: none; services remain down.
- Files: `unifiedanalyzer/src/pipeline/graph_analytics.py` and its tests.
- Do: replace the node-by-node select/write loop with bounded set-based or
  batch upsert using the existing transaction/error behavior.
- Acceptance: baseline/candidate keys, scores, ranks, and metadata match;
  query count falls materially; memory and connection bounds are recorded.
- Done when: focused and affected analyzer tests pass.

## R3: Durable exact calibration cache

- Depends on: none; services remain down.
- Files: `unifiedanalyzer/src/pipeline/identity_calibration.py`,
  `calibration_watchdog.py`, the existing migration location, and tests.
- Do: add a durable fingerprint-keyed result cache; invalidate on any label
  content or relevant code/schema revision; preserve normal watchdog output.
- Acceptance: unchanged labels hit cache and return the exact prior validation;
  content change and algorithm revision miss cache; no count-only cache key.
- Done when: migration and focused tests pass, including restart persistence.

## R4a: Resolver differential characterization

- Depends on: none; services remain down.
- Files: `unifiedanalyzer/src/pipeline/entity_resolver.py` and resolver tests.
- Do: measure nested-loop scoring and establish a canonical merge/review
  candidate output over frozen and adversarial-name fixtures.
- Acceptance: fixture corpus captures duplicate, merged-away, emoji, near-name,
  and non-match cases; scoring calls and duration are recorded.
- Done when: exact-output gate exists; no pruning change yet.

## R4b: Resolver exact candidate reduction

- Depends on: R4a.
- Files: `unifiedanalyzer/src/pipeline/entity_resolver.py` and resolver tests.
- Do: implement only a candidate block/scorer replacement that preserves the
  R4a canonical output; keep merge audit/calibration behavior unchanged.
- Acceptance: output equality on corpus and adversarial fixtures; no
  `IndexError` regression for merged-away candidates; measured scoring calls
  decline.
- Done when: focused and affected analyzer tests pass.

## R5: Embedding batch and bounded-write benchmark

- Depends on: none; services remain down.
- Files: `unifiedanalyzer/src/pipeline/timeline_embedder.py`,
  `text_embedder.py`, and embedding tests.
- Do: benchmark batch sizes 32/64/128 within memory bounds and evaluate a
  bounded write path; retain 5,000-item cap, ordering, model, values, and
  index correctness.
- Acceptance: selected configuration has identical vector bytes/checksums and
  row counts, documented peak memory, and better throughput than 32.
- Done when: benchmark and affected tests pass; no unbounded backlog drain.

## R6: Measure collector proximity transfer, no redesign

- Depends on: a future explicit authorization to run the collector; it is
  blocked while services remain down.
- Files: `unifiedcollector/src/core/proximity.py` and existing metrics/logs.
- Do: capture snapshot duration, rows, bytes, database time, and destination
  apply time for the 537,737-row transfer. Do not implement delta/tombstones.
- Acceptance: a representative sample reports all five metrics without changing
  snapshot output or 900-second scheduling.
- Done when: evidence can support or reject a later delta design.

## R7: Future dependency-safe phase DAG proposal

- Depends on: R1b, R2, R3, R4b, R5, a new live baseline, and explicit restart
  authorization.
- Files: `unifiedanalyzer/src/pipeline/incremental_runner.py`,
  `phase_registry.py`, and orchestration tests.
- Do: propose (not automatically ship) a dependency-complete DAG with resource
  caps and cancellation/metric behavior. Every existing semantic dependency
  must be represented before any concurrent execution.
- Acceptance: test graph rejects undeclared conflicts, respects CPU/RAM/DB
  caps, preserves failure visibility, and matches serial output on fixtures.
- Done when: a separately approved implementation plan exists.
