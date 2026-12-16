"""Periodic handler registry for the scheduler.

Each entry is an instance of `PeriodicHandler` (see `base.py`). The scheduler's
``_tick`` loop iterates this list, calling ``should_run(ctx)`` then ``run(ctx)``
for each handler. Fault isolation: a failure in one handler must not stop
subsequent handlers on the same tick — the dispatcher wraps each call.

Registry is populated by handler modules on import (via ``HANDLERS.append(...)``)
so adding a new periodic job is a pure additive change: one new file, one
import, no edits to a monolithic ``_tick``.

All periodic handlers from the LOGIC-005 scheduler split are now
extracted. Step 15 will collapse the residual ``Scheduler`` shims.
"""
from __future__ import annotations

from .archive_fallback import ArchiveFallbackHandler
from .auto_target_seed import AutoTargetSeedHandler
from .base import PeriodicHandler, SchedulerContext
from .browser_maintenance import BrowserMaintenanceHandler
from .bridge_unpaired_alert import BridgeUnpairedAlertHandler
from .browser_rotation import BrowserRotationHandler
from .cookie_check import CookieCheckHandler
from .gc_collection_runs import GcCollectionRunsHandler
from .graph_edges import BuildGraphEdgesHandler
from .heartbeat import HeartbeatHandler
from .phone_intel import PhoneIntelHandler
from .profile_probe_feeder import ProfileProbeFeederHandler
from .postgres_idle_txn_alert import PostgresIdleTxnAlertHandler
from .realtime_feed_alert import RealtimeFeedAlertHandler
from .recon_seed import ReconSeedHandler
from .reconcile_identities import ReconcileIdentitiesHandler
from .status_delta import StatusDeltaHandler
from .wa_pairing_alert import WaPairingAlertHandler
from .wa_staging_merge import WhatsappStagingMergeHandler
from .watchdog_stale_alert import WatchdogStaleAlertHandler
from .host_memory_alert import HostMemoryAlertHandler
from .memory_recovery import MemoryRecoveryHandler

HANDLERS: list[PeriodicHandler] = [
    HeartbeatHandler(),
    StatusDeltaHandler(),
    ReconcileIdentitiesHandler(),
    CookieCheckHandler(),
    GcCollectionRunsHandler(),
    ReconSeedHandler(),
    PhoneIntelHandler(),
    ProfileProbeFeederHandler(),
    BuildGraphEdgesHandler(),
    BridgeUnpairedAlertHandler(),
    WaPairingAlertHandler(),
    RealtimeFeedAlertHandler(),
    WatchdogStaleAlertHandler(),
    PostgresIdleTxnAlertHandler(),
    WhatsappStagingMergeHandler(),
    HostMemoryAlertHandler(),
    MemoryRecoveryHandler(),
    ArchiveFallbackHandler(),
    BrowserRotationHandler(),
    AutoTargetSeedHandler(),
    BrowserMaintenanceHandler(),
]

__all__ = [
    "HANDLERS",
    "PeriodicHandler",
    "SchedulerContext",
    "HeartbeatHandler",
    "StatusDeltaHandler",
    "ReconcileIdentitiesHandler",
    "CookieCheckHandler",
    "GcCollectionRunsHandler",
    "ReconSeedHandler",
    "PhoneIntelHandler",
    "ProfileProbeFeederHandler",
    "BuildGraphEdgesHandler",
    "BridgeUnpairedAlertHandler",
    "WaPairingAlertHandler",
    "RealtimeFeedAlertHandler",
    "WatchdogStaleAlertHandler",
    "PostgresIdleTxnAlertHandler",
    "WhatsappStagingMergeHandler",
    "HostMemoryAlertHandler",
    "MemoryRecoveryHandler",
]
