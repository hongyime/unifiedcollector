"""Compose hash guard for the reconciled storage-root state.

The pre-recovery dirty default
``${UNIFIEDCOLLECTOR_HOST_ROOT:-/media/sg-ultra/unifiedcollector}`` replaced
``${UNIFIEDCOLLECTOR_HOST_ROOT:-/media/seagate-expansion/unifiedcollector}``
across every volume mount. Task 0 froze that dirty file as authoritative
(``task-0-source-manifest.tsv`` row for ``docker/docker-compose.yml``; the
rendered ``compose_sha256`` identity in ``task-0-artifact-identity.json``
covers the same state), and the recovery plan reconciles it as intended.

The task-30 public-only guard, task-31 module policy, task-34 meaningful
healthcheck, task-35 private evidence mount/resource limits, task-37
fail-closed admission-policy/state mounts, and task-42 fail-closed internal
secret/dashboard bindings are part of the
reviewed Compose state. Any further compose byte change -- commands, ports,
healthchecks, or an unknown storage root -- must fail here loudly instead of
drifting silently.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[2] / "docker" / "docker-compose.yml"

# Reviewed Compose state after the source-health/capture rollout and Snapchat
# native-public recovery. Further Compose changes must update this guard in the
# same reviewed commit.
# Reconciled 2026-12-04: the frozen hash had gone stale against several reviewed
# commits that tuned env only (Strava per-cycle cap, website timeout/retry +
# per-domain politeness knobs, Telegram priority-accounts/DLQ consumer settings,
# UC_EXTENSION_EXPECTED_VERSION 1.23.126->1.23.128). Full `git diff` audited:
# env values + a comment only -- no command/port/volume/image/storage-root change
# (the sg-ultra default is unchanged). Re-froze to the current reviewed state so
# the guard again catches the next unreviewed byte change.
# 2026-12-05: BLUESKY_STREAM_CANARY_ENABLED default 0->1 (+ comment) after the
# canary produced a ready receipt; env-only, no other byte changed.
# 2026-12-05: removed unused SOCIAL_INGEST_DM_SAMPLE_CONCURRENCY (TikTok DM
# capture deleted); env-only.
# 2026-12-12: UC_EXTENSION_EXPECTED_VERSION 1.23.128->1.23.129 for the CORS/tab
# fix rollout; env-only, reviewed in the same commit.
# 2026-12-13: T06 profile-probe consolidation — collector_snapchat/airbnb/
# bluesky/pinterest replaced by one collector_profiles service (768m, runner
# without --source, env union of the four). Reviewed in the same commit;
# storage-root default unchanged.
# 2026-12-16: T02 pool-budget trims (whatsapp 20->10, dashboard 16->6,
# spiderfoot/website 6->4; Sigma 154->130 so Sigma+reserve(30)<=160).
# Env-only pool values, reviewed in the same commit.
# 2026-12-16: Wave A watchdog health-sample volume/env (../tmp mount +
# WATCHDOG_HEALTH_SAMPLES_PATH). Reviewed in the same commit.
# 2026-12-17: scheduler env_file mount for the Telegram topic map
# (./env/realtime_feed.env + comment). Env-only; no port/volume/command/
# storage-root change. Audited in the following commit.
# 2026-12-18: REDIS_PASSWORD wired into the 17 media-writing collectors and
# browser_ingest so realtime per-source delivery can enqueue. Env-only; no
# port/volume/command/storage-root change.
FROZEN_COMPOSE_SHA256 = "64200f5d564974fa2fd462478a3e86ce65cf146f03fc01563a9f52093e1ebaa0"

# The reconciled intended storage root (task 29).
INTENDED_ROOT = "/media/sg-ultra/unifiedcollector"
_ROOT_DEFAULT = re.compile(r"UNIFIEDCOLLECTOR_HOST_ROOT:-([^}]+)\}")


def _compose_sha256() -> str:
    return hashlib.sha256(COMPOSE.read_bytes()).hexdigest()


def test_compose_file_matches_the_reconciled_frozen_hash() -> None:
    assert _compose_sha256() == FROZEN_COMPOSE_SHA256


def test_compose_default_storage_root_is_the_intended_sg_ultra_root() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "seagate-expansion" not in text
    defaults = _ROOT_DEFAULT.findall(text)
    assert defaults, "UNIFIEDCOLLECTOR_HOST_ROOT default missing from compose"
    assert set(defaults) == {INTENDED_ROOT}


def test_whatsapp_history_sync_and_deep_backfill_are_enabled() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert text.count('SYNC_FULL_HISTORY: "true"') == 2
    assert text.count('WHATSAPP_DEEP_BACKFILL: "true"') == 2
