import asyncio
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import MutableSet
from dataclasses import dataclass
from pathlib import Path

from .checkpoint import CheckpointManager
from .drive_check import check_drive, DRIVE_PATH
from .file_naming import build_filename, parse_filename
from .rate_limiter import AdaptiveRateLimiter
from .resilience import CircuitBreaker, wait_for_internet
from .scrape_pacing import sleep_rate_limit
from .user_agent import UserAgentPool
from .collection_surface import normalize_collection_surface
from .vault import (
    VAULT_ROOT,
    assert_media_write_allowed,
    verify_media_item_db_consistency,
    write_artifact_sidecar,
    write_atomic_artifact,
    write_media_sidecar,
)

logger = logging.getLogger(__name__)


class _KnownIdCache(MutableSet[str]):
    """Fixed-size recency set; database uniqueness remains the dedupe authority."""

    CAPACITY = 50_000

    def __init__(self) -> None:
        self._items: OrderedDict[str, None] = OrderedDict()

    def __contains__(self, value: object) -> bool:
        if not isinstance(value, str) or value not in self._items:
            return False
        self._items.move_to_end(value)
        return True

    def __iter__(self):
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def add(self, value: str) -> None:
        self._items.pop(value, None)
        self._items[value] = None
        if len(self._items) > self.CAPACITY:
            self._items.popitem(last=False)

    def update(self, values) -> None:
        for value in values:
            self.add(value)

    def discard(self, value: str) -> None:
        self._items.pop(value, None)


try:
    from asyncpg.exceptions import QueryCanceledError
except Exception:  # pragma: no cover - asyncpg is present in production.
    class QueryCanceledError(Exception):  # type: ignore[no-redef]
        pass


def _media_db_consistency_timeout_ms() -> int:
    try:
        seconds = float(os.getenv("COLLECTOR_MEDIA_DB_CONSISTENCY_TIMEOUT_SECONDS", "3"))
    except (TypeError, ValueError):
        seconds = 3.0
    return max(0, int(seconds * 1000))


def _is_canonical_vault_blob_path(file_path: str | os.PathLike[str] | None) -> bool:
    if not file_path:
        return False
    try:
        path = Path(file_path).resolve(strict=False)
        blob_root = (VAULT_ROOT / "media" / "blobs").resolve(strict=False)
        path.relative_to(blob_root)
        return True
    except Exception:
        return False


def _unlink_duplicate_media_file(file_path: str | os.PathLike[str] | None) -> None:
    """Remove only per-occurrence duplicate files, never shared vault blobs."""
    if not file_path or _is_canonical_vault_blob_path(file_path):
        return
    try:
        path = Path(file_path)
        if path.exists():
            path.unlink()
    except Exception:
        pass


SUBFEED_SUCCESS = "success"
SUBFEED_EMPTY_VALID = "empty_valid"
SUBFEED_ERROR = "error"
_SUBFEED_STATUSES = frozenset({SUBFEED_SUCCESS, SUBFEED_EMPTY_VALID, SUBFEED_ERROR})


@dataclass(frozen=True)
class SubfeedOutcome:
    """One named subfeed's outcome for a run (T05: primary ≠ secondary)."""

    name: str
    status: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.status not in _SUBFEED_STATUSES:
            raise ValueError(f"invalid subfeed status: {self.status!r}")


def aggregate_overall_status(outcomes) -> str:
    """'partial' when any recorded subfeed errored, else 'complete'."""
    values = outcomes.values() if isinstance(outcomes, dict) else outcomes
    return "partial" if any(o.status == SUBFEED_ERROR for o in values) else "complete"


class BaseCollector(ABC):
    """Base class for all source collectors."""

    SOURCE_NAME: str = ""
    USE_HUMAN_RATE_LIMITER: bool = False
    USE_ACCOUNT_POOL: bool = False
    # Provenance tag written to media_items.ingest_path (P2 review §3). Default is
    # the server-side cookie path; realtime messaging collectors override this to
    # 'messaging'. The browser-extension bridge (browser_ingest) sets 'extension' in its
    # own INSERT. See migration add_media_items_ingest_path.sql.
    INGEST_PATH: str = "headless"

    def __init__(self):
        if not self.SOURCE_NAME:
            raise ValueError("Subclass must set SOURCE_NAME")

        self.pool = None
        if self.USE_HUMAN_RATE_LIMITER:
            from .human_rate_limiter import HumanLikeRateLimiter
            self.rate_limiter = HumanLikeRateLimiter()
        else:
            self.rate_limiter = AdaptiveRateLimiter()
        self.circuit_breaker = CircuitBreaker(failure_threshold=5)
        self.checkpoint = CheckpointManager(self.SOURCE_NAME)
        self.drive_ok = check_drive()
        self._stop = threading.Event()
        self.user_agents = UserAgentPool()
        self.account_pool = None
        self._known_ids: MutableSet[str] = _KnownIdCache()
        # Media reconciler: bounded, drive-gated, tombstoning re-download of
        # media_items whose backing file is gone (feature_gap_analysis #5). Gated
        # by COLLECTOR_RECOVER_MISSING; no-op/fast-path when disabled or a source
        # has already completed its refill. See src/core/reconciler.py.
        from .reconciler import Reconciler
        self.reconciler = Reconciler(self.SOURCE_NAME)
        # Progress signal for the worker's zero-progress watchdog. Counts items
        # actually persisted (real INSERT into media_items, not dedup-skips).
        # The worker samples this before/after each collect cycle; a cycle that
        # had targets but did not advance this counter is a "zero-progress" cycle.
        self._progress_count: int = 0
        self._last_source_health_heartbeat: float | None = None
        # Set by a collector when a no-write cycle is intentional, for example
        # when a safer browser/extension path is already fresh.
        self._intentional_idle_reason: str | None = None
        # Set only after a collector has received a usable upstream response.
        # A completed local/no-target loop must not satisfy source freshness.
        self._upstream_check_succeeded = False
        # WorkerService may inject these to serialize risky active scrape phases
        # for sources that share platform anti-bot infrastructure.
        self._collect_mutex_acquire = None
        self._collect_mutex_release = None

    @property
    def progress_count(self) -> int:
        """Monotonic count of items actually persisted since process start."""
        return self._progress_count

    async def heartbeat_source_health(self, *, min_interval_seconds: float = 300.0) -> None:
        """Best-effort source_health heartbeat for successful zero-new-row work.

        Worker-level health normally follows ``progress_count`` so real media
        inserts update source_health. Some collectors can spend hours scanning
        duplicate-heavy queues without new inserts; they should still be able to
        prove liveness after a successful bounded unit of work.
        """
        if self.pool is None:
            return
        now = time.monotonic()
        if (
            self._last_source_health_heartbeat is not None
            and min_interval_seconds > 0
            and now - self._last_source_health_heartbeat < min_interval_seconds
        ):
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO source_health
                        (source, status, last_error, last_success_at, last_checked_at,
                         freshness_state, blocker, crash_count, updated_at)
                    VALUES ($1, 'running', NULL, NOW(), NOW(), 'checked', NULL, 0, NOW())
                    ON CONFLICT (source) DO UPDATE
                    SET status='running',
                        last_error=NULL,
                        last_success_at=NOW(),
                        last_checked_at=NOW(),
                        freshness_state='checked',
                        blocker=NULL,
                        crash_count=0,
                        updated_at=NOW()
                    """,
                    self.SOURCE_NAME,
                )
            self._last_source_health_heartbeat = now
            self._upstream_check_succeeded = True
        except Exception:
            logger.debug("source_health heartbeat failed for %s", self.SOURCE_NAME, exc_info=True)

    def record_subfeed_outcome(self, name: str, status: str, detail: str = "") -> None:
        """Record one subfeed's outcome for this run (latest per name wins)."""
        outcomes = getattr(self, "_subfeed_outcomes", None)
        if outcomes is None:
            outcomes = self._subfeed_outcomes = {}
        outcomes[name] = SubfeedOutcome(name=name, status=status, detail=str(detail)[:200])

    @property
    def subfeed_outcomes(self) -> dict:
        return dict(getattr(self, "_subfeed_outcomes", {}) or {})

    def overall_run_status(self) -> str:
        return aggregate_overall_status(self.subfeed_outcomes)

    @property
    def intentional_idle_reason(self) -> str | None:
        return self._intentional_idle_reason

    @property
    def upstream_check_succeeded(self) -> bool:
        return self._upstream_check_succeeded

    def record_upstream_check(self) -> None:
        """Record an in-memory eligible check for this run.

        Collectors call this only after authentication and a usable upstream
        response; the worker persists it once the cycle completes.
        """
        self._upstream_check_succeeded = True

    def set_pool(self, pool):
        self.pool = pool
        self.checkpoint.set_pool(pool)
        self.reconciler.set_pool(pool)

    @property
    def media_dir(self) -> Path:
        return Path(DRIVE_PATH) / self.SOURCE_NAME

    # --- Abstract interface ---

    @abstractmethod
    async def collect(self, targets: list[str]):
        """Main collection method — fetch metadata and queue downloads."""

    @abstractmethod
    async def download_media(self, item: dict):
        """Download and save a single media item."""

    # --- Backfill interface ---

    async def get_backfill_items(self, batch_size: int) -> list[dict]:
        """Return up to batch_size items that need media downloaded.

        Each dict must have at minimum: entity_id, content_id, source_url.
        Additional keys (entity_name, content_type, metadata) are passed
        through to download_media().

        Default: returns [] (no backfill). Override in subclasses that have
        historical records missing media files.
        """
        return []

    async def run_backfill(self):
        """Fetch backfill items and download each via download_media().

        Called at the END of each collect() cycle by run(), after the main
        collection pass. Uses the existing DLQ for failures.
        """
        batch_size = int(os.getenv("BACKFILL_BATCH_SIZE", "100"))
        items = await self.get_backfill_items(batch_size)
        if not items:
            return 0

        downloaded = 0
        for item in items:
            if self._stop.is_set():
                break
            content_id = item.get("content_id", "")
            if self.is_known(content_id):
                continue
            try:
                result = await self.download_media(item)
                if result is not False:
                    downloaded += 1
            except Exception as e:
                logger.warning("%s backfill failed %s: %s",
                               self.SOURCE_NAME, content_id, e)
                # Count the failed re-download so the reconciler can tombstone an
                # item that's permanently unavailable (expired/lost source asset).
                self.reconciler.record_failure(content_id)
                try:
                    await self.send_to_dlq(
                        item.get("entity_id", ""),
                        content_id,
                        str(e)[:500],
                    )
                except Exception:
                    logger.debug("%s: DLQ insert also failed for %s",
                                 self.SOURCE_NAME, content_id, exc_info=True)
        if downloaded:
            logger.info("%s: backfilled %d/%d items",
                        self.SOURCE_NAME, downloaded, len(items))
        return downloaded

    # --- Lifecycle ---

    async def run(self, targets: list[str]):
        """Entry point with all safety checks."""
        self._intentional_idle_reason = None
        self._upstream_check_succeeded = False
        self._subfeed_outcomes = {}
        if self.pool is not None:
            from .source_controls import is_manually_paused
            pause_reason = await is_manually_paused(self.pool, self.SOURCE_NAME)
            if pause_reason:
                self._intentional_idle_reason = f"operator pause: {pause_reason}"
                logger.info("%s: waiting for explicit operator resume (%s)", self.SOURCE_NAME, pause_reason)
                return
        self.drive_ok = check_drive()
        if not self.drive_ok:
            message = f"Drive not mounted. Pausing {self.SOURCE_NAME}."
            await self._queue_file_heavy_pause(message)
            raise RuntimeError(message)
        try:
            assert_media_write_allowed(self.media_dir / ".collector_write_check")
        except RuntimeError as exc:
            message = f"Vault/media path not writable. Pausing {self.SOURCE_NAME}: {exc}"
            await self._queue_file_heavy_pause(message)
            raise RuntimeError(message) from exc

        # Circuit breaker: skip entire cycle if open (too many recent failures).
        if not self.circuit_breaker.allow_request():
            logger.warning(
                "%s: circuit breaker OPEN — skipping collection cycle "
                "(will retry after recovery timeout)",
                self.SOURCE_NAME,
            )
            return

        self.media_dir.mkdir(parents=True, exist_ok=True)
        await self._seed_known_ids()
        await self.checkpoint.load_progress()
        await self.checkpoint.reset_if_stale()
        await self.checkpoint.mark_running()

        # Reset the reconciler's per-cycle counters (budget + auto-complete
        # tracking; see is_known). Each run() == one collect cycle.
        self.reconciler.reset_cycle()
        progress_before = self._progress_count

        logger.info("Starting %s collector (%d known items)", self.SOURCE_NAME, len(self._known_ids))
        mutex_handle = None
        try:
            acquire_mutex = self._collect_mutex_acquire
            release_mutex = self._collect_mutex_release
            mutex_scope = getattr(self, "COLLECT_MUTEX_SCOPE", "cycle")
            if callable(acquire_mutex) and mutex_scope != "operation":
                mutex_handle = await acquire_mutex(self.SOURCE_NAME)
                if mutex_handle is False:
                    self._intentional_idle_reason = (
                        f"{self.SOURCE_NAME} shared scrape mutex is busy"
                    )
                    logger.info(
                        "%s: shared scrape mutex is busy; skipping active collect slice",
                        self.SOURCE_NAME,
                    )
                    return
            try:
                await self.collect(targets)
            finally:
                if callable(release_mutex) and mutex_handle not in (None, False):
                    await release_mutex(mutex_handle)
                    mutex_handle = None
            self.circuit_breaker.record_success()
            await self.run_backfill()
            # Generic extractors are a source-local last resort.  They consume
            # only rows handed off after this collector's native/browser budget.
            if self.pool is not None:
                from .extractor_fallback import _YTDLP_SOURCES, run_extractor_fallback
                if self.SOURCE_NAME in _YTDLP_SOURCES:
                    try:
                        await run_extractor_fallback(self.pool, self.SOURCE_NAME)
                    except Exception:
                        logger.warning("%s extractor fallback cycle failed", self.SOURCE_NAME, exc_info=True)
        except Exception as e:
            self.circuit_breaker.record_failure()
            if self.should_notify_run_error(e):
                await self._notify_run_error(e)
            else:
                logger.debug(
                    "%s: suppressed run-error notification for %s",
                    self.SOURCE_NAME,
                    type(e).__name__,
                )
            raise
        else:
            await self._notify_run_summary(self._progress_count - progress_before)
            if self.subfeed_outcomes:
                detail = ", ".join(
                    f"{name}={outcome.status}" + (f"({outcome.detail})" if outcome.detail else "")
                    for name, outcome in sorted(self.subfeed_outcomes.items())
                )
                if self.overall_run_status() == "partial":
                    logger.warning(
                        "%s run PARTIAL (collected=%d): %s",
                        self.SOURCE_NAME, self._progress_count - progress_before, detail,
                    )
                else:
                    logger.info("%s run complete: %s", self.SOURCE_NAME, detail)
            # Proactive reconciler sweep — re-download media_items whose file is
            # missing (drives refill independent of what collect() re-encountered).
            # Runs before finalize so _missing_seen reflects the true gap.
            await self.reconciler.sweep()
            # Reconciler bookkeeping: alert on an abnormal missing-rate, persist
            # tombstones, auto-complete the source's refill, rotate the shard.
            await self.reconciler.maybe_alert(len(self._known_ids))
            await self.reconciler.finalize_cycle()
            self.reconciler.advance_shard()
        finally:
            await self.checkpoint.mark_idle()
            logger.info("Stopped %s collector", self.SOURCE_NAME)

    # --- Telegram notifications (best-effort; never disturb collection) ---

    async def _notify_run_summary(self, collected: int):
        """Optional per-cycle summary. Off by default (COLLECTOR_NOTIFY_SUMMARIES)
        to avoid flooding the group during a large media refill — the scheduler's
        periodic heartbeat is the primary 'where things stand' signal."""
        if os.getenv("COLLECTOR_NOTIFY_SUMMARIES", "").lower() not in ("1", "true", "yes"):
            return
        try:
            from src.notifications import alerts
            payload: dict = {"collected": collected}
            if self.subfeed_outcomes:
                payload["overall_status"] = self.overall_run_status()
                payload["subfeeds"] = {
                    name: {"status": outcome.status, "detail": outcome.detail}
                    for name, outcome in sorted(self.subfeed_outcomes.items())
                }
            await alerts.notify_collection_summary(self.SOURCE_NAME, payload)
        except Exception:
            logger.debug("notify_collection_summary failed", exc_info=True)

    async def _notify_run_error(self, error: Exception):
        try:
            from src.notifications import alerts
            await alerts.notify_error(self.SOURCE_NAME, error)
        except Exception:
            logger.debug("notify_error failed", exc_info=True)

    def should_notify_run_error(self, error: Exception) -> bool:
        """Return False for source-specific expected transient failures."""
        return True

    async def _seed_known_ids(self):
        """DB-first dedup seed (P3-3). Replaces the per-instance O(files) disk
        scan of media_dir, which slowed over time and raced across telegram's
        multi-workers sharing one media_dir. media_items UNIQUE(source,content_id)
        is the dedup authority; we seed the in-memory cache from it with bounded
        indexed pages. save_media_item still relies on ON CONFLICT, so a missed
        cache entry only costs one harmless insert attempt, never a duplicate.
        """
        if self.pool is None:
            return
        # Load persisted reconciler state (done-flag, tombstones). If the source
        # already completed its refill, reconciler.active goes False (fast path).
        await self.reconciler.load_state()
        recover = self.reconciler.active
        batch_size = max(1, int(os.getenv("COLLECTOR_KNOWN_ID_SEED_BATCH", "5000")))
        query_timeout = max(
            1.0, float(os.getenv("COLLECTOR_KNOWN_ID_SEED_QUERY_TIMEOUT", "30"))
        )
        total = 0
        last_content_id = ""
        seed_recovery_paths = recover and os.getenv(
            "COLLECTOR_KNOWN_ID_SEED_FILE_PATHS", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        try:
            async with self.pool.acquire() as conn:
                # Seed content IDs through the existing (source, content_id)
                # index. Full file_path hydration is opt-in because it turns the
                # Telegram startup seed into a large heap read when recovery is
                # enabled.
                while True:
                    if seed_recovery_paths:
                        rows = await conn.fetch(
                            """
                            SELECT content_id, file_path
                            FROM media_items
                            WHERE source = $1
                              AND content_id > $2
                            ORDER BY content_id
                            LIMIT $3
                            """,
                            self.SOURCE_NAME,
                            last_content_id,
                            batch_size,
                            timeout=query_timeout,
                        )
                    else:
                        rows = await conn.fetch(
                            """
                            SELECT content_id
                            FROM media_items
                            WHERE source = $1
                              AND content_id > $2
                            ORDER BY content_id
                            LIMIT $3
                            """,
                            self.SOURCE_NAME,
                            last_content_id,
                            batch_size,
                            timeout=query_timeout,
                        )
                    if not rows:
                        break
                    for r in rows:
                        cid = r["content_id"]
                        if cid:
                            self._known_ids.add(cid)
                            if seed_recovery_paths:
                                self.reconciler.note_known(cid, r["file_path"])
                    total += len(rows)
                    last_content_id = rows[-1]["content_id"] or last_content_id
                    if len(rows) < batch_size:
                        break
                    await asyncio.sleep(0)
            if total:
                logger.info(
                    "Seeded %d known %s content_ids from DB in pages of %d%s",
                    total,
                    self.SOURCE_NAME,
                    batch_size,
                    " [reconciler paths ON]"
                    if seed_recovery_paths
                    else (" [reconciler path seed skipped]" if recover else ""),
                )
        except Exception:
            logger.warning(
                "%s: DB known-id seed stopped after %d rows; relying on ON CONFLICT",
                self.SOURCE_NAME,
                total,
                exc_info=True,
            )

    def _scan_existing_media(self):
        """DEPRECATED (P3-3): legacy disk scan, kept as a fallback only. Use
        _seed_known_ids() which is DB-backed and multi-worker safe."""
        count = 0
        for f in self.media_dir.iterdir():
            if f.is_file() and not f.name.endswith(".tmp"):
                parsed = parse_filename(f.name, source_name=self.SOURCE_NAME)
                if parsed and parsed["source"] == self.SOURCE_NAME:
                    self._known_ids.add(parsed["content_id"])
                    count += 1
        if count:
            logger.info("Disk scan found %d existing %s items", count, self.SOURCE_NAME)

    def is_known(self, content_id: str) -> bool:
        if content_id not in self._known_ids:
            return False
        # Reconciler: a known id whose backing file is gone is treated as unknown
        # (bounded per cycle, tombstone-aware) so the collector re-downloads it.
        if self.reconciler.should_recover(content_id):
            return False
        return True

    def stop(self):
        self._stop.set()

    async def mark_target_collected(self, target_id: str):
        """Update collection_targets after successfully collecting a target."""
        if self.pool is None:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.execute("""
                    UPDATE collection_targets
                    SET collection_count = collection_count + 1,
                        last_collection_at = NOW(),
                        status = 'completed'
                    WHERE source = $1 AND target_id = $2
                """, self.SOURCE_NAME, target_id)
        except Exception as e:
            logger.debug("Failed to update collection_targets for %s/%s: %s", 
                        self.SOURCE_NAME, target_id, e)

    # --- File I/O ---

    def save_json(self, data: dict, filename: str) -> Path:
        """Save a dictionary as a JSON file atomically."""
        dest = self.media_dir / filename
        assert_media_write_allowed(dest)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        content = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        fd, tmp_path = tempfile.mkstemp(dir=self.media_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, dest)
            sidecar = write_artifact_sidecar(
                source=self.SOURCE_NAME,
                artifact_kind="json",
                file_path=str(dest),
                metadata={"filename": str(filename)},
            )
            if sidecar.enabled and not sidecar.ok:
                logger.warning(
                    "%s: JSON artifact sidecar write failed for %s: %s",
                    self.SOURCE_NAME,
                    dest,
                    sidecar.error,
                )
            logger.debug("Saved JSON %s", dest)
            return dest
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    def save_file(self, data: bytes, filename: str, metadata: dict | None = None) -> Path:
        """Persist a binary artifact through the canonical vault blob writer."""
        dest = self.media_dir / filename
        assert_media_write_allowed(dest)
        meta = dict(metadata or {})
        artifact = write_atomic_artifact(
            source=self.SOURCE_NAME,
            artifact_id=f"save_file/{Path(filename).stem}",
            artifact_kind="media_blob",
            data=data,
            extension=Path(filename).suffix.lstrip(".") or None,
            metadata={
                **meta,
                "filename": str(filename),
                "legacy_path": str(dest),
                "rebuild_target_tables": ["media_items"],
            },
            root=VAULT_ROOT,
        )
        if artifact.path is None:
            raise RuntimeError(f"vault artifact write failed: {artifact.error}")
        if artifact.partial:
            logger.warning(
                "%s: save_file artifact partial for %s: %s",
                self.SOURCE_NAME,
                filename,
                artifact.error,
            )

        parsed = parse_filename(filename, source_name=self.SOURCE_NAME)
        if parsed:
            self._known_ids.add(parsed["content_id"])
        logger.debug("Saved %s via vault blob %s", filename, artifact.path)
        return artifact.path

    def build_filename(self, entity_id: str, entity_name: str,
                       content_type: str, content_id: str,
                       timestamp=None, extension: str = "jpg") -> str:
        return build_filename(
            self.SOURCE_NAME, entity_id, entity_name,
            content_type, content_id, timestamp, extension,
        )

    @staticmethod
    def sha256_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    # --- DB helpers ---

    async def insert_media_item(self, *, entity_id: str, entity_name: str,
                                content_type: str, content_id: str,
                                filename: str, file_path: str,
                                file_size: int | None = None,
                                width: int | None = None, height: int | None = None,
                                sha256: str | None = None,
                                source_url: str | None = None,
                                metadata: dict | None = None,
                                kind: str | None = None,
                                collection_surface: str | None = None) -> bool:
        """Insert into media_items. Returns False on duplicate (same source+content_id).

        For profile_photo items, sha256 is auto-computed from the file on disk
        if not provided, since the analyzer needs hashes for identity matching.

        ``source_url`` CONTRACT (audit 2026-07-07, commits 9b0e7d6..8c81214):
          Every collector MUST pass a source_url representing the canonical,
          human-openable URL for the media's source page (video / post /
          profile / etc.) so unifiedanalyzer can trace a stored file back to
          its origin AND the media reconciler can re-fetch on drive corruption.

          For platforms with genuinely no public URL (WhatsApp media is
          mediaKey-encrypted and expiring; private Telegram DMs have no /c/
          form), use a stable URI scheme instead:
              whatsapp://<chat_jid>/<msg_id>
              tg://…  (currently we leave DMs NULL — matches
                       _build_telegram_source_url behaviour).

          Each collector implements a ``_build_<source>_source_url(item)``
          @staticmethod that derives the URL from item-dict fields
          (content_type + content_id + entity_name/id + any per-source
          extras like chat_username). Test cases live alongside the
          helper — see the 7 fix commits between 9b0e7d6 and 8c81214 for
          the pattern.
        """
        if sha256 is None and content_type == "profile_photo" and file_path:
            try:
                data = Path(file_path).read_bytes()
                sha256 = self.sha256_bytes(data)
            except Exception:
                logger.debug("auto-sha256 for profile_photo %s failed", file_path, exc_info=True)

        # Tier 5: best-effort EXIF GPS from the saved photo. Merged into the
        # metadata jsonb as `exif_gps`; None (the common case — platforms strip
        # EXIF) leaves metadata untouched. Pure-local, never raises.
        try:
            from .exif_gps import extract_gps, is_exif_enabled, _IMAGE_CONTENT_TYPES
            if (is_exif_enabled() and file_path
                    and content_type in _IMAGE_CONTENT_TYPES):
                gps = extract_gps(file_path)
                if gps:
                    metadata = dict(metadata or {})
                    metadata.setdefault("exif_gps", gps)
        except Exception:
            logger.debug("EXIF GPS hook failed for %s", file_path, exc_info=True)

        # CROSS-COLLECTOR content dedup: for platforms scraped by BOTH the headless
        # collector and the browser extension (instagram/tiktok/lemon8) + the OSINT
        # sources, skip storing bytes we already have under a different content_id
        # (the two paths key content_ids differently). Messaging sources are EXCLUDED
        # — the same media legitimately appears in multiple chats there.
        # Sidecar I/O is synchronous (vault probe write + fsync). Write it before
        # taking a pooled connection so DB pool slots are not pinned on disk I/O.
        sidecar = write_media_sidecar(
            source=self.SOURCE_NAME,
            entity_id=entity_id,
            entity_name=entity_name,
            content_type=content_type,
            content_id=content_id,
            filename=filename,
            file_path=file_path,
            file_size=file_size,
            width=width,
            height=height,
            sha256=sha256,
            source_url=source_url,
            metadata=metadata,
            ingest_path=self.INGEST_PATH,
            kind=kind,
        )
        sidecar_meta = {
            "vault_sidecar": {
                "enabled": sidecar.enabled,
                "ok": sidecar.ok,
                "path": sidecar.relative_path,
                "error": sidecar.error,
            }
        }
        unlink_duplicate_after_release = False
        try:
            async with self.pool.acquire() as conn:
                if sha256 and self.SOURCE_NAME in (
                    "instagram", "tiktok", "lemon8", "threads", "facebook", "x",
                    "search", "website", "github", "strava",
                ):
                    try:
                        dup = await conn.fetchval(
                            "SELECT 1 FROM media_items WHERE source=$1 AND sha256=$2 LIMIT 1",
                            self.SOURCE_NAME, sha256,
                        )
                        if dup:
                            unlink_duplicate_after_release = True
                            try:
                                from src.notifications import realtime_delivery
                                await realtime_delivery.record_with_conn(
                                    conn,
                                    source=self.SOURCE_NAME,
                                    content_id=content_id,
                                    status="deduped",
                                    reason="duplicate_suppressed",
                                    file_size=file_size,
                                    content_type=content_type,
                                )
                            except Exception:
                                logger.debug(
                                    "realtime delivery duplicate ledger failed for %s/%s",
                                    self.SOURCE_NAME,
                                    content_id,
                                    exc_info=True,
                                )
                            logger.debug("cross-collector dup skipped: %s sha=%s", self.SOURCE_NAME, sha256[:12])
                            return False
                    except Exception:
                        pass

                # ATOMIC dedup (P2 review §3): `ON CONFLICT DO NOTHING` (no target) skips on
                # ANY unique violation — both the (source, content_id) index and the partial
                # unique (source, sha256) index (uq_media_source_sha256, in-scope sources).
                # This replaces the old racy SELECT-then-INSERT sha256 pre-check + the
                # UniqueViolationError catch: two concurrent tasks can no longer both insert
                # the same bytes under different content_ids. The advisory sha256 pre-check
                # above still runs first to delete the redundant blob in the common case;
                # the DB constraint is the backstop for the race it couldn't close.
                surface = normalize_collection_surface(
                    collection_surface,
                    context=(metadata or {}).get("collection_surface") or (metadata or {}).get("surface"),
                )
                status = await conn.execute(
                    """
                    INSERT INTO media_items
                        (source, entity_id, entity_name, content_type, content_id,
                         filename, file_path, file_size, width, height,
                         sha256, source_url, metadata, ingest_path, kind, collection_surface)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14,
                            COALESCE($15, 'post'),$16)
                    ON CONFLICT DO NOTHING
                    """,
                    self.SOURCE_NAME, entity_id, entity_name, content_type, content_id,
                    filename, file_path, file_size, width, height,
                    sha256, source_url, json.dumps(metadata, default=str) if metadata is not None else None,
                    self.INGEST_PATH, kind, surface,
                )
            
                # asyncpg returns the command tag, e.g. "INSERT 0 1" (stored) / "INSERT 0 0"
                # (a unique conflict skipped it).
                if status.endswith(" 1"):
                    try:
                        await conn.execute(
                            """
                            UPDATE media_items
                            SET metadata = COALESCE(metadata, '{}'::jsonb) || $3::jsonb
                            WHERE source = $1 AND content_id = $2
                            """,
                            self.SOURCE_NAME,
                            content_id,
                            json.dumps(sidecar_meta, default=str),
                        )
                        if sidecar.enabled and not sidecar.ok:
                            await conn.execute(
                                """
                                INSERT INTO dead_letter_queue (source, entity_id, content_id, error_message)
                                VALUES ($1, $2, $3, $4)
                                """,
                                self.SOURCE_NAME,
                                entity_id,
                                content_id,
                                f"vault sidecar write failed: {sidecar.error}",
                            )
                    except Exception:
                        logger.warning(
                            "vault sidecar status update failed for %s/%s",
                            self.SOURCE_NAME,
                            content_id,
                            exc_info=True,
                        )
                
                    try:
                        timeout_ms = _media_db_consistency_timeout_ms()
                        async def record_consistency() -> None:
                            consistency = await verify_media_item_db_consistency(
                                conn,
                                source=self.SOURCE_NAME,
                                content_id=content_id,
                                file_path=file_path,
                                file_size=file_size,
                                sha256=sha256,
                                sidecar_path=sidecar.relative_path if sidecar.enabled else None,
                            )
                            consistency_meta = {
                                "vault_artifact_db_consistency": {
                                    "ok": consistency.ok,
                                    "errors": list(consistency.errors),
                                }
                            }
                            await conn.execute(
                                """
                                UPDATE media_items
                                SET metadata = COALESCE(metadata, '{}'::jsonb) || $3::jsonb
                                WHERE source = $1 AND content_id = $2
                                """,
                                self.SOURCE_NAME,
                                content_id,
                                json.dumps(consistency_meta, default=str),
                            )
                            if not consistency.ok:
                                await conn.execute(
                                    """
                                    INSERT INTO dead_letter_queue (source, entity_id, content_id, error_message)
                                    VALUES ($1, $2, $3, $4)
                                    """,
                                    self.SOURCE_NAME,
                                    entity_id,
                                    content_id,
                                    "vault artifact db consistency failed: "
                                    + "; ".join(consistency.errors),
                                )

                        if timeout_ms > 0 and callable(getattr(conn, "transaction", None)):
                            async with conn.transaction():
                                await conn.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
                                await record_consistency()
                        elif timeout_ms > 0:
                            await record_consistency()
                        else:
                            logger.debug(
                                "vault artifact db consistency check disabled for %s/%s",
                                self.SOURCE_NAME,
                                content_id,
                            )
                    except (asyncio.TimeoutError, TimeoutError, QueryCanceledError):
                        logger.info(
                            "vault artifact db consistency check timed out for %s/%s; media row kept",
                            self.SOURCE_NAME,
                            content_id,
                        )
                    except Exception:
                        logger.warning(
                            "vault artifact db consistency check failed for %s/%s",
                            self.SOURCE_NAME,
                            content_id,
                            exc_info=True,
                        )
                else:
                    try:
                        from src.notifications import realtime_delivery
                        await realtime_delivery.record_with_conn(
                            conn,
                            source=self.SOURCE_NAME,
                            content_id=content_id,
                            status="deduped",
                            reason="duplicate_suppressed",
                            file_size=file_size,
                            content_type=content_type,
                        )
                    except Exception:
                        logger.debug(
                            "realtime delivery duplicate ledger failed for %s/%s",
                            self.SOURCE_NAME,
                            content_id,
                            exc_info=True,
                        )
                    logger.debug("Duplicate skipped (content_id or sha256): %s/%s", self.SOURCE_NAME, content_id)
                    return False

                self._progress_count += 1
                # Real-time post feed: fire-and-forget enqueue. Never raises, never
                # blocks. Disabled/no-Redis is a silent no-op. See
                # src/notifications/realtime_feed.py.
                enqueue_result = {"status": "stored_only", "reason": "enqueue_not_attempted"}
                try:
                    from src.notifications import realtime_feed
                    enqueue_result = realtime_feed.enqueue_from_insert(
                        source=self.SOURCE_NAME,
                        entity_name=entity_name,
                        content_id=content_id,
                        file_path=file_path,
                        source_url=source_url,
                        sha256=sha256,
                        metadata=metadata,
                        kind=kind,
                        content_type=content_type,
                        file_size=file_size,
                    )
                except Exception:
                    logger.debug(
                        "realtime_feed enqueue failed for %s/%s",
                        self.SOURCE_NAME, content_id, exc_info=True,
                    )
                    enqueue_result = {"status": "stored_only", "reason": "enqueue_failed"}
                try:
                    from src.notifications import realtime_delivery
                    await realtime_delivery.record_with_conn(
                        conn,
                        source=self.SOURCE_NAME,
                        content_id=content_id,
                        status=str(enqueue_result.get("status") or "stored_only"),
                        reason=enqueue_result.get("reason"),
                        file_size=file_size,
                        content_type=content_type,
                    )
                except Exception:
                    logger.debug(
                        "realtime delivery enqueue ledger failed for %s/%s",
                        self.SOURCE_NAME,
                        content_id,
                        exc_info=True,
                    )
                return True
        finally:
            if unlink_duplicate_after_release:
                _unlink_duplicate_media_file(file_path)
        logger.debug("Duplicate skipped (content_id or sha256): %s/%s", self.SOURCE_NAME, content_id)
        return False

    async def send_to_dlq(self, entity_id: str, content_id: str, error: str):
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO dead_letter_queue (source, entity_id, content_id, error_message)
                VALUES ($1, $2, $3, $4)
                """,
                self.SOURCE_NAME, entity_id, content_id, error,
            )

    async def _queue_file_heavy_pause(self, error: str) -> None:
        """Record a visible queue item when file-backed collection is paused."""
        if self.pool is None:
            logger.warning("%s: %s", self.SOURCE_NAME, error)
            return
        try:
            await self.send_to_dlq(
                self.SOURCE_NAME,
                "__vault_unavailable__",
                f"file-heavy collection paused: {error}",
            )
        except Exception:
            logger.warning("%s: failed to queue file-heavy pause", self.SOURCE_NAME, exc_info=True)

    # --- Helpers ---

    async def wait_rate_limit(self, domain: str | None = None):
        domain = domain or self.SOURCE_NAME
        delay = self.rate_limiter.get_delay(domain)
        if delay > 0:
            await sleep_rate_limit(delay)

    async def ensure_internet(self):
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, wait_for_internet,
            "8.8.8.8", 53, 3.0, 10.0, self._stop,
        )
