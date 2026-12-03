"""Collector vault helpers.

The collector DB is the live index, but the Z: vault is the durable evidence
store. This module centralizes path handling and per-artifact sidecar writes so
collectors do not each invent their own recovery metadata format.
"""
from __future__ import annotations

import gzip
import io
import json
import logging
import os
import re
import shutil
import tempfile
import time
import hashlib
from uuid import uuid4
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


SIDECARS_ENABLED = _env_bool("COLLECTOR_SIDECARS_ENABLED", True)


def _unconfigured_drive_default() -> str:
    """Media path to assume when no vault env var is set.

    On Windows this is the legacy ``Z:`` vault. On any other OS a bare
    ``Z:/unifiedcollector/media`` is a *relative* path that ``Path`` resolves
    under the current working directory, silently polluting the repo with a
    ``./Z:/`` tree. Off Windows we therefore return an absolute sentinel that
    does not exist, so the vault health checks fail closed (a loud
    ``RuntimeError``) instead of writing to the wrong place. Real deployments
    set ``COLLECTOR_VAULT_ROOT`` / ``COLLECTOR_DRIVE_PATH`` explicitly.
    """
    if os.name == "nt":
        return "Z:/unifiedcollector/media"
    return "/nonexistent/unifiedcollector/media"


def _default_vault_root() -> Path:
    configured = os.getenv("COLLECTOR_VAULT_ROOT")
    if configured:
        return Path(configured).resolve()
    container_root = Path("/vault")
    if container_root.exists() and container_root.is_dir():
        return container_root.resolve()
    drive_path = Path(os.getenv("COLLECTOR_DRIVE_PATH", _unconfigured_drive_default()))
    # When set, the media dir sits one level below the vault root, so sidecars
    # belong one level up. The container default is /media, where only that
    # directory is mounted; keep sidecars under /media until the compose
    # root-vault mount lands everywhere.
    if drive_path.as_posix() not in {"/media", "media"} and drive_path.name.lower() == "media":
        return drive_path.parent.resolve()
    return drive_path.resolve()


VAULT_ROOT = _default_vault_root()


@dataclass(frozen=True)
class VaultHealth:
    root: Path
    available: bool
    writable: bool
    free_bytes: int | None = None
    total_bytes: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class HistoricalMediaStorageGate:
    allowed: bool
    free_bytes: int | None
    reserve_bytes: int | None
    reason: str | None = None


HISTORICAL_MEDIA_MIN_FREE_BYTES = 750 * 1024**3


def _historical_media_min_free_bytes() -> int:
    try:
        return max(0, int(os.getenv("HISTORICAL_MEDIA_MIN_FREE_BYTES", str(HISTORICAL_MEDIA_MIN_FREE_BYTES))))
    except ValueError:
        return HISTORICAL_MEDIA_MIN_FREE_BYTES


def historical_media_storage_gate(root: Path = VAULT_ROOT) -> HistoricalMediaStorageGate:
    """Reserve the larger of configured (750 GiB by default) or 20% of the vault."""
    try:
        usage = shutil.disk_usage(root)
    except OSError as exc:
        return HistoricalMediaStorageGate(False, None, None, f"storage check failed: {exc}")
    reserve_bytes = max(_historical_media_min_free_bytes(), usage.total // 5)
    if usage.free <= reserve_bytes:
        return HistoricalMediaStorageGate(
            False,
            int(usage.free),
            int(reserve_bytes),
            f"free space {usage.free} is at or below historical-media reserve {reserve_bytes}",
        )
    return HistoricalMediaStorageGate(True, int(usage.free), int(reserve_bytes))


@dataclass(frozen=True)
class SidecarResult:
    enabled: bool
    ok: bool
    path: Path | None = None
    relative_path: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class RawPayloadResult:
    ok: bool
    path: Path | None = None
    relative_path: str | None = None
    sidecar: SidecarResult | None = None
    error: str | None = None


@dataclass(frozen=True)
class AtomicArtifactResult:
    ok: bool
    partial: bool
    source: str
    artifact_id: str
    artifact_kind: str
    sha256: str | None = None
    file_size: int | None = None
    path: Path | None = None
    relative_path: str | None = None
    blob_path: Path | None = None
    blob_relative_path: str | None = None
    sidecar: SidecarResult | None = None
    duplicate_blob: bool = False
    db_recorded: bool = False
    error: str | None = None


@dataclass(frozen=True)
class ArtifactDbConsistencyResult:
    ok: bool
    errors: tuple[str, ...] = ()


_SIDECAR_REQUIRED_TOP_LEVEL_FIELDS = (
    "schema_version",
    "artifact_kind",
    "artifact_id",
    "source",
    "ingest_path",
    "collection_priority",
    "entity",
    "content",
    "file",
    "timestamps",
    "raw_payload",
    "provenance",
    "metadata",
)

_SIDECAR_REQUIRED_NESTED_FIELDS = {
    "entity": ("id", "name"),
    "content": ("type", "kind", "id", "filename", "source_url", "caption", "text"),
    "file": ("path", "absolute_path", "size", "width", "height", "sha256"),
    "timestamps": ("collected_at", "posted_at", "discovered_at"),
    "raw_payload": ("inline", "path"),
    "provenance": (
        "platform_ids",
        "collection_account",
        "scrape_run_id",
        "extension_version",
        "request_url",
        "http_status",
        "rate_limit_scope",
        "partial",
    ),
}

_SIDECAR_REQUIRED_OBJECT_FIELDS = (*_SIDECAR_REQUIRED_NESTED_FIELDS.keys(), "metadata")

_SIDECAR_REQUIRED_VALUE_FIELDS = (
    "schema_version",
    "artifact_kind",
    "artifact_id",
    "source",
    "ingest_path",
    "entity.id",
    "content.type",
    "content.kind",
    "content.id",
    "content.filename",
    "file.path",
    "timestamps.collected_at",
)

_MEDIA_REBUILD_REQUIRED_FIELDS = (
    "source",
    "entity.id",
    "entity.name",
    "content.type",
    "content.id",
    "content.filename",
    "file.path",
    "file.size",
    "file.sha256",
)

_MISSING = object()


def _is_missing_value(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _sidecar_value(payload: Mapping[str, Any], field_path: str) -> Any:
    current: Any = payload
    for part in field_path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return _MISSING
        current = current[part]
    return current


def validate_sidecar_payload(payload: Any) -> list[str]:
    """Return schema errors for required collector vault sidecar fields."""
    if not isinstance(payload, Mapping):
        return ["sidecar payload must be a JSON object"]

    errors: list[str] = []
    missing = [field for field in _SIDECAR_REQUIRED_TOP_LEVEL_FIELDS if field not in payload]
    errors.extend(missing)

    for field in _SIDECAR_REQUIRED_OBJECT_FIELDS:
        if field in payload and not isinstance(payload[field], Mapping):
            errors.append(f"{field} must be an object")

    for section, fields in _SIDECAR_REQUIRED_NESTED_FIELDS.items():
        value = payload.get(section)
        if not isinstance(value, Mapping):
            continue
        errors.extend(f"{section}.{field}" for field in fields if field not in value)

    for field_path in _SIDECAR_REQUIRED_VALUE_FIELDS:
        if field_path in errors:
            continue
        value = _sidecar_value(payload, field_path)
        if value is _MISSING:
            continue
        if _is_missing_value(value):
            errors.append(f"{field_path} is required")

    schema_version = payload.get("schema_version")
    if "schema_version" not in missing and not _is_missing_value(schema_version) and schema_version != 1:
        errors.append("schema_version must be 1")

    artifact_kind = payload.get("artifact_kind")
    if "artifact_kind" not in missing and not _is_missing_value(artifact_kind) and artifact_kind != "media":
        errors.append("artifact_kind must be media")

    return errors


def validate_sidecar_file(path: str | os.PathLike[str]) -> list[str]:
    """Load a JSON sidecar file and return required-field schema errors."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        return [f"sidecar file unreadable: {exc}"]
    except json.JSONDecodeError as exc:
        return [f"sidecar file invalid JSON: {exc.msg}"]
    return validate_sidecar_payload(payload)


def vault_health(root: Path = VAULT_ROOT) -> VaultHealth:
    """Return mount/writability health for the canonical vault root."""
    if not root.exists() or not root.is_dir():
        return VaultHealth(root=root, available=False, writable=False, error="vault root missing")
    free_bytes = None
    total_bytes = None
    try:
        usage = shutil.disk_usage(root)
        free_bytes = int(usage.free)
        total_bytes = int(usage.total)
    except OSError:
        pass
    probe = root / f".vault_check.{os.getpid()}.{time.time_ns()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return VaultHealth(root=root, available=True, writable=True, free_bytes=free_bytes, total_bytes=total_bytes)
    except OSError as exc:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return VaultHealth(
            root=root,
            available=True,
            writable=False,
            free_bytes=free_bytes,
            total_bytes=total_bytes,
            error=str(exc),
        )


async def vault_artifact_counts(conn, *, timeout: float | None = 10.0) -> dict[str, int | bool | str]:
    """DB-backed artifact health counts used by dashboards and Telegram."""
    counts: dict[str, int | bool | str] = {
        "sidecar_failures": 0,
        "artifacts_queued": 0,
        "artifacts_partial": 0,
        "artifacts_quarantined": 0,
        "artifacts_missing_sidecar": 0,
        "artifacts_missing_sidecar_estimated": True,
        "artifacts_missing_sidecar_recent_24h": 0,
    }
    errors: list[str] = []

    async def fetch_count(key: str, query: str) -> None:
        try:
            counts[key] = int(await conn.fetchval(query, timeout=timeout) or 0)
        except Exception as exc:
            errors.append(f"{key}:{exc.__class__.__name__}")

    await fetch_count(
        "sidecar_failures",
        """
        SELECT COUNT(*)::int
        FROM dead_letter_queue
        WHERE error_message LIKE 'vault sidecar write failed:%'
        """,
    )
    await fetch_count(
        "artifacts_queued",
        """
        SELECT COUNT(*)::int
        FROM dead_letter_queue
        WHERE status IN ('pending', 'in_progress')
          AND error_message LIKE 'vault sidecar write failed:%'
        """,
    )
    await fetch_count(
        "artifacts_partial",
        """
        SELECT COUNT(*)::int
        FROM media_items
        WHERE COALESCE(metadata->'vault_artifact'->>'quarantined', 'false') <> 'true'
          AND (
            (
              metadata ? 'vault_sidecar'
              AND metadata->'vault_sidecar'->>'ok' = 'false'
            ) OR (
              metadata ? 'vault_artifact'
              AND (
                metadata->'vault_artifact'->>'ok' = 'false'
                OR metadata->'vault_artifact'->>'sidecar_ok' = 'false'
                OR metadata->'vault_artifact'->>'partial' = 'true'
              )
            )
          )
        """,
    )
    await fetch_count(
        "artifacts_quarantined",
        """
        SELECT COUNT(*)::int
        FROM media_items
        WHERE metadata ? 'vault_artifact'
          AND metadata->'vault_artifact'->>'quarantined' = 'true'
        """,
    )
    await fetch_count(
        "artifacts_missing_sidecar",
        """
        SELECT COALESCE(
          (
            SELECT CASE
              WHEN c.reltuples < 0 THEN 0
              ELSE c.reltuples::bigint
            END
            FROM pg_class c
            WHERE c.oid = to_regclass('public.idx_media_missing_occurrence_sidecar')
          ),
          0
        )::int
        """,
    )
    await fetch_count(
        "artifacts_missing_sidecar_recent_24h",
        """
        SELECT COUNT(*)::int
        FROM media_items
        WHERE file_path IS NOT NULL
          AND file_path <> ''
          AND content_id IS NOT NULL
          AND content_id <> ''
          AND collected_at >= now() - interval '24 hours'
          AND NOT (COALESCE(metadata, '{}'::jsonb) ? 'vault_sidecar')
          AND NOT (
            COALESCE(metadata, '{}'::jsonb) ? 'vault_artifact'
            AND COALESCE(metadata->'vault_artifact'->>'sidecar_path', '') <> ''
          )
        """,
    )

    if errors:
        counts["counts_error"] = "; ".join(errors)
        counts["counts_partial"] = True
    return counts


def ensure_vault_available(root: Path = VAULT_ROOT) -> None:
    health = vault_health(root)
    if not health.available or not health.writable:
        raise RuntimeError(f"collector vault unavailable: {health.error or root}")


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _media_root_from_env(root: Path = VAULT_ROOT) -> Path:
    return Path(os.getenv("COLLECTOR_DRIVE_PATH", str(root / "media"))).resolve(strict=False)


def _assert_media_root_mirrors_vault(media_root: Path, vault_media: Path) -> None:
    token = f"{os.getpid()}:{time.time_ns()}"
    name = f".vault_media_check.{os.getpid()}.{time.time_ns()}"
    media_probe = media_root / name
    vault_probe = vault_media / name
    try:
        media_probe.write_text(token, encoding="utf-8")
        if not vault_probe.exists() or vault_probe.read_text(encoding="utf-8") != token:
            raise RuntimeError(
                f"collector media root {media_root} is not linked to vault media {vault_media}"
            )
    finally:
        for probe in {media_probe, vault_probe}:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass


def assert_media_write_allowed(
    dest_path: str | os.PathLike[str],
    *,
    root: Path = VAULT_ROOT,
    media_root: str | os.PathLike[str] | None = None,
) -> None:
    """Fail closed before media/artifact writes.

    The container normally has both /vault (Z:/unifiedcollector) and /media
    (Z:/unifiedcollector/media) mounted. A healthy /vault alone is not enough:
    if /media is missing Docker/Python can create a local directory and the
    collector would falsely appear to be collecting. This guard verifies the
    destination, media root, and vault mirror relationship before file writes.
    """
    ensure_vault_available(root)

    root_path = root.resolve(strict=False)
    media_path = Path(media_root).resolve(strict=False) if media_root is not None else _media_root_from_env(root_path)
    if not media_path.exists() or not media_path.is_dir():
        raise RuntimeError(f"collector media root missing or not a directory: {media_path}")

    dest = Path(dest_path)
    if not dest.is_absolute():
        dest = media_path / dest
    dest = dest.resolve(strict=False)
    if not _is_relative_to(dest, media_path):
        raise RuntimeError(f"collector write destination escapes media root: {dest} not under {media_path}")

    if _is_relative_to(media_path, root_path):
        return

    vault_media = (root_path / "media").resolve(strict=False)
    if not vault_media.exists() or not vault_media.is_dir():
        raise RuntimeError(f"vault media mirror missing or not a directory: {vault_media}")
    _assert_media_root_mirrors_vault(media_path, vault_media)


def relative_to_vault(path: str | os.PathLike[str] | None, root: Path = VAULT_ROOT) -> str | None:
    """Best-effort vault-relative path for stable DB/sidecar references."""
    if not path:
        return None
    try:
        p = Path(path).resolve()
        return p.relative_to(root).as_posix()
    except Exception:
        return str(path)


_SAFE_PART_RE = re.compile(r"[^A-Za-z0-9_.=-]+")
_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")


def _safe_part(value: Any, *, fallback: str = "unknown", limit: int = 96) -> str:
    text = str(value or fallback).strip() or fallback
    text = _SAFE_PART_RE.sub("_", text)
    return text[:limit].strip("._") or fallback


def sidecar_path_for_media(
    *,
    source: str,
    content_id: str,
    collected_at: datetime | None = None,
    root: Path = VAULT_ROOT,
) -> Path:
    ts = collected_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (
        root
        / "sidecars"
        / _safe_part(source)
        / f"{ts:%Y}"
        / f"{ts:%m}"
        / f"{_safe_part(content_id, limit=140)}.json"
    )


def sidecar_path_for_artifact(
    *,
    source: str,
    artifact_id: str,
    artifact_kind: str,
    collected_at: datetime | None = None,
    root: Path = VAULT_ROOT,
) -> Path:
    ts = collected_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    digest = hashlib.sha256(artifact_id.encode("utf-8")).hexdigest()[:16]
    leaf = f"{digest}_{_safe_part(Path(artifact_id).name, fallback=artifact_kind, limit=96)}.json"
    return (
        root
        / "sidecars"
        / "artifacts"
        / _safe_part(source)
        / f"{ts:%Y}"
        / f"{ts:%m}"
        / leaf
    )


def raw_payload_path(
    *,
    source: str,
    artifact_id: str,
    extension: str = "json",
    collected_at: datetime | None = None,
    root: Path = VAULT_ROOT,
) -> Path:
    ts = collected_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    safe_ext = _safe_part(extension, fallback="json", limit=16).lstrip(".") or "json"
    digest = hashlib.sha256(f"{source}:{artifact_id}".encode("utf-8")).hexdigest()[:16]
    leaf = f"{digest}_{_safe_part(Path(artifact_id).name, fallback='payload', limit=96)}.{safe_ext}"
    return (
        root
        / "raw"
        / _safe_part(source)
        / f"{ts:%Y}"
        / f"{ts:%m}"
        / leaf
    )


def blob_path_for_sha256(
    sha256: str,
    *,
    extension: str | None = None,
    root: Path = VAULT_ROOT,
) -> Path:
    """Canonical future location for a physical media blob keyed by sha256.

    Source occurrences keep their own sidecars and DB rows. This path is only
    the shared physical-file target, so provenance is not lost when multiple
    sources resolve to the same bytes.
    """
    digest = str(sha256 or "").strip().lower()
    if not _SHA256_RE.match(digest):
        raise ValueError("sha256 must be a 64-character hex digest")

    suffix = ""
    if extension:
        clean_ext = _safe_part(str(extension).lower(), fallback="", limit=16).lstrip(".")
        if clean_ext:
            suffix = f".{clean_ext}"

    return root / "media" / "blobs" / digest[:2] / digest[2:4] / f"{digest}{suffix}"



def _finalize_write(tmp: Path, path: Path) -> None:
    """Move temp file to final path, working on all filesystems.

    Tries atomic os.replace first (fast, preserves atomicity on Linux).
    Falls back to copy+delete for filesystems where atomic rename fails
    (e.g. NTFS ntfs3 driver, especially on cross-directory moves).
    """
    try:
        tmp.replace(path)
        return
    except OSError:
        # NTFS and some network filesystems reject atomic rename.
        # Copy+delete is slower but works everywhere.
        pass

    # Copy beside the destination so a failed copy cannot poison the sha256 blob.
    partial = path.with_name(f"{path.name}.part-{uuid4().hex[:8]}")
    try:
        shutil.copy2(tmp, partial)
        with partial.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(partial, path)
    except BaseException:
        for leftover in (partial, tmp):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    tmp.unlink(missing_ok=True)


def _copyfile_atomic(source: Path, path: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copyfile(source, tmp)
        with tmp.open("rb") as handle:
            os.fsync(handle.fileno())
        _finalize_write(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            if content and not content.endswith("\n"):
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        _finalize_write(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        _finalize_write(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, sort_keys=True, indent=2, default=str)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        _finalize_write(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _sha256_path(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _raw_payload_text(payload: Any, *, extension: str) -> str:
    base_extension = extension[:-3] if extension.endswith(".gz") else extension
    if base_extension == "jsonl":
        rows = payload if isinstance(payload, list) else [payload]
        return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n" for row in rows)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, default=str) + "\n"


def _raw_payload_bytes(payload: Any, *, extension: str) -> tuple[bytes, int | None]:
    text = _raw_payload_text(payload, extension=extension)
    raw = text.encode("utf-8")
    if extension.endswith(".gz"):
        return gzip.compress(raw, compresslevel=6, mtime=0), len(raw)
    return raw, None


class _CountingTextWriter:
    """Text writer wrapper that tracks UTF-8 bytes without buffering payloads."""

    def __init__(self, handle):
        self.handle = handle
        self.bytes_written = 0

    def write(self, text: str) -> int:
        value = str(text)
        self.bytes_written += len(value.encode("utf-8"))
        return self.handle.write(value)


def _stream_raw_payload_text(writer: _CountingTextWriter, payload: Any, *, extension: str) -> None:
    base_extension = extension[:-3] if extension.endswith(".gz") else extension
    if base_extension == "jsonl":
        rows = payload if isinstance(payload, list) else [payload]
        for row in rows:
            json.dump(row, writer, ensure_ascii=False, sort_keys=True, default=str)
            writer.write("\n")
        return
    json.dump(payload, writer, ensure_ascii=False, sort_keys=True, indent=2, default=str)
    writer.write("\n")


def _atomic_write_raw_payload(path: Path, payload: Any, *, extension: str) -> int | None:
    """Atomically write raw payloads without materializing whole JSON in memory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        if extension.endswith(".gz"):
            with os.fdopen(fd, "wb") as raw_file:
                with gzip.GzipFile(fileobj=raw_file, mode="wb", compresslevel=6, mtime=0) as gz_file:
                    text_file = io.TextIOWrapper(gz_file, encoding="utf-8", newline="\n")
                    writer = _CountingTextWriter(text_file)
                    _stream_raw_payload_text(writer, payload, extension=extension)
                    text_file.flush()
                    text_file.detach()
                raw_file.flush()
                os.fsync(raw_file.fileno())
            _finalize_write(tmp, path)
            return writer.bytes_written

        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as text_file:
            writer = _CountingTextWriter(text_file)
            _stream_raw_payload_text(writer, payload, extension=extension)
            text_file.flush()
            os.fsync(text_file.fileno())
        _finalize_write(tmp, path)
        return None
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _raw_payload_extension(extension: str | None) -> str:
    raw = str(extension or "json").strip().lower().lstrip(".") or "json"
    if raw in {"json", "jsonl", "json.gz", "jsonl.gz"}:
        return raw
    return _safe_part(raw, fallback="json", limit=16).lstrip(".") or "json"


def _rebuild_contract(
    metadata: dict[str, Any],
    *,
    default_target_tables: list[str] | None = None,
    default_required_fields: tuple[str, ...] = (),
) -> dict[str, Any]:
    configured = metadata.get("rebuild")
    if isinstance(configured, Mapping):
        target_tables = configured.get("target_tables") or configured.get("tables")
        required_fields = configured.get("required_fields")
    else:
        target_tables = metadata.get("rebuild_target_tables") or metadata.get("rebuild_tables")
        required_fields = metadata.get("rebuild_required_fields")

    if isinstance(target_tables, str):
        target_tables = [target_tables]
    if not isinstance(target_tables, list):
        target_tables = default_target_tables or []
    target_tables = [str(table) for table in target_tables if table]

    if isinstance(required_fields, str):
        required_fields = [required_fields]
    if not isinstance(required_fields, list):
        required_fields = list(default_required_fields)
    required_fields = [str(field) for field in required_fields if field]

    return {
        "target_tables": target_tables,
        "required_fields": required_fields,
    }


def _raw_payload_reference(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize raw-payload provenance into the sidecar's standard block."""
    refs = metadata.get("raw_payload_refs")
    if isinstance(refs, tuple):
        refs = list(refs)
    if not isinstance(refs, list):
        refs = []

    path = (
        metadata.get("raw_payload_path")
        or metadata.get("raw_payload_relative_path")
        or metadata.get("raw_payload_file")
    )
    sidecar_path = (
        metadata.get("raw_payload_sidecar_path")
        or metadata.get("raw_payload_sidecar")
    )
    artifact_id = metadata.get("raw_payload_artifact_id")

    if path or sidecar_path or artifact_id:
        ref = {
            "path": path,
            "sidecar_path": sidecar_path,
            "artifact_id": artifact_id,
        }
        if ref not in refs:
            refs = [*refs, ref]

    return {
        "inline": metadata.get("raw"),
        "path": path,
        "sidecar_path": sidecar_path,
        "artifact_id": artifact_id,
        "refs": refs,
    }


def _sidecar_provenance(metadata: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "platform_ids": metadata.get("platform_ids"),
        "collection_account": metadata.get("collection_account"),
        "scrape_run_id": metadata.get("scrape_run_id"),
        "extension_version": metadata.get("extension_version"),
        "request_url": metadata.get("request_url"),
        "http_status": metadata.get("http_status"),
        "rate_limit_scope": metadata.get("rate_limit_scope"),
        "partial": bool(metadata.get("partial", False)),
    }


def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except Exception:
        return getattr(row, key, None)


def _json_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except Exception:
            return {}
    return {}


def _normalize_db_path(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value)
    try:
        return os.path.normcase(str(Path(raw).resolve(strict=False)))
    except Exception:
        return os.path.normcase(raw)


async def verify_media_item_db_consistency(
    conn: Any,
    *,
    source: str,
    content_id: str,
    file_path: str | os.PathLike[str] | None,
    file_size: int | None = None,
    sha256: str | None = None,
    sidecar_path: str | None = None,
) -> ArtifactDbConsistencyResult:
    """Verify the media_items row matches the artifact written to the vault."""
    row = await conn.fetchrow(
        """
        SELECT file_path, file_size, sha256, metadata
        FROM media_items
        WHERE source = $1 AND content_id = $2
        """,
        source,
        content_id,
    )
    if not row:
        return ArtifactDbConsistencyResult(False, ("media_items row missing",))

    errors: list[str] = []
    expected_path = _normalize_db_path(file_path)
    actual_path = _normalize_db_path(_row_value(row, "file_path"))
    if expected_path and actual_path != expected_path:
        errors.append("file_path mismatch")

    if file_size is not None:
        try:
            actual_size = int(_row_value(row, "file_size"))
        except Exception:
            actual_size = None
        if actual_size != int(file_size):
            errors.append("file_size mismatch")

    if sha256:
        actual_sha = str(_row_value(row, "sha256") or "").lower()
        if actual_sha != str(sha256).lower():
            errors.append("sha256 mismatch")

    if sidecar_path:
        metadata = _json_metadata(_row_value(row, "metadata"))
        sidecar = metadata.get("vault_sidecar") if isinstance(metadata, Mapping) else None
        artifact = metadata.get("vault_artifact") if isinstance(metadata, Mapping) else None
        sidecar_ok = False
        if isinstance(sidecar, Mapping):
            if sidecar.get("path") == sidecar_path and sidecar.get("ok") is True:
                sidecar_ok = True
            elif sidecar.get("path") == sidecar_path:
                errors.append("vault_sidecar not ok")
        if isinstance(artifact, Mapping):
            artifact_sidecar_path = artifact.get("sidecar_path")
            artifact_ok = artifact.get("sidecar_ok")
            if artifact_sidecar_path == sidecar_path and artifact_ok is not False:
                sidecar_ok = True
            elif artifact_sidecar_path == sidecar_path:
                errors.append("vault_artifact sidecar not ok")
        if not sidecar_ok:
            errors.append("vault sidecar metadata missing")

    return ArtifactDbConsistencyResult(not errors, tuple(errors))


def write_atomic_artifact(
    *,
    source: str,
    artifact_id: str,
    artifact_kind: str,
    data: bytes,
    extension: str | None = None,
    metadata: dict | None = None,
    expected_sha256: str | None = None,
    root: Path = VAULT_ROOT,
    db_writer=None,
) -> AtomicArtifactResult:
    """Write a file-backed artifact as one logical vault operation.

    This is the shared Phase-2 primitive for new migrations: bytes go to a temp
    file under the vault, the hash and size are verified, the file moves to the
    canonical sha256 blob path, a sidecar is written, and an optional DB callback
    records the occurrence. Any failure after a blob write is reported as
    ``partial=True`` so a repair queue can safely pick it up.
    """
    metadata = dict(metadata or {})
    try:
        ensure_vault_available(root)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            error=str(exc),
        )

    if not isinstance(data, (bytes, bytearray)):
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            error="artifact data must be bytes",
        )

    payload = bytes(data)
    size = len(payload)
    digest = hashlib.sha256(payload).hexdigest()
    if expected_sha256 and expected_sha256.lower() != digest:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            error="checksum mismatch before write",
        )

    try:
        blob_path = blob_path_for_sha256(digest, extension=extension, root=root)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            error=str(exc),
        )

    tmp_dir = root / "media" / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{_safe_part(artifact_kind)}.", suffix=".tmp", dir=str(tmp_dir))
    tmp = Path(tmp_name)
    duplicate_blob = False
    blob_written = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if tmp.stat().st_size != size or _sha256_path(tmp) != digest:
            raise RuntimeError("checksum mismatch after temp write")

        blob_path.parent.mkdir(parents=True, exist_ok=True)
        if blob_path.exists():
            duplicate_blob = True
            if blob_path.stat().st_size != size or _sha256_path(blob_path) != digest:
                raise RuntimeError("existing blob checksum mismatch")
            tmp.unlink(missing_ok=True)
        else:
            _finalize_write(tmp, blob_path)
            blob_written = True

        if blob_path.stat().st_size != size or _sha256_path(blob_path) != digest:
            raise RuntimeError("checksum mismatch after blob move")

        sidecar_meta = {
            **metadata,
            "original_artifact_id": artifact_id,
            "blob_path": relative_to_vault(blob_path, root),
            "sha256": digest,
            "file_size": size,
        }
        sidecar = write_artifact_sidecar(
            source=source,
            artifact_kind=artifact_kind,
            file_path=str(blob_path),
            metadata=sidecar_meta,
            file_size=size,
            sha256=digest,
            root=root,
        )
        if not sidecar.ok:
            return AtomicArtifactResult(
                ok=False,
                partial=True,
                source=source,
                artifact_id=artifact_id,
                artifact_kind=artifact_kind,
                sha256=digest,
                file_size=size,
                path=blob_path,
                relative_path=relative_to_vault(blob_path, root),
                blob_path=blob_path,
                blob_relative_path=relative_to_vault(blob_path, root),
                sidecar=sidecar,
                duplicate_blob=duplicate_blob,
                error=f"sidecar write failed: {sidecar.error}",
            )

        result = AtomicArtifactResult(
            ok=True,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            path=blob_path,
            relative_path=relative_to_vault(blob_path, root),
            blob_path=blob_path,
            blob_relative_path=relative_to_vault(blob_path, root),
            sidecar=sidecar,
            duplicate_blob=duplicate_blob,
        )
        if db_writer is None:
            return result
        try:
            db_writer(result)
        except Exception as exc:
            return replace(result, ok=False, partial=True, error=f"db write failed: {exc}")
        return replace(result, db_recorded=True)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=blob_written or blob_path.exists(),
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            path=blob_path if blob_path.exists() else None,
            relative_path=relative_to_vault(blob_path, root) if blob_path.exists() else None,
            blob_path=blob_path if blob_path.exists() else None,
            blob_relative_path=relative_to_vault(blob_path, root) if blob_path.exists() else None,
            duplicate_blob=duplicate_blob,
            error=str(exc),
        )
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def write_atomic_artifact_from_path(
    *,
    source: str,
    artifact_id: str,
    artifact_kind: str,
    source_path: str | os.PathLike[str],
    extension: str | None = None,
    metadata: dict | None = None,
    expected_sha256: str | None = None,
    root: Path = VAULT_ROOT,
    db_writer=None,
    delete_source: bool = False,
) -> AtomicArtifactResult:
    """Commit an already-streamed temp file into the canonical vault blob path."""
    metadata = dict(metadata or {})
    try:
        ensure_vault_available(root)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            error=str(exc),
        )

    src = Path(source_path)
    try:
        if not src.exists() or not src.is_file():
            raise RuntimeError(f"artifact source missing: {src}")
        size = src.stat().st_size
        digest = _sha256_path(src)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            error=str(exc),
        )

    if expected_sha256 and expected_sha256.lower() != digest:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            error="checksum mismatch before write",
        )

    try:
        blob_path = blob_path_for_sha256(digest, extension=extension, root=root)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            error=str(exc),
        )

    duplicate_blob = False
    blob_written = False
    try:
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        if blob_path.exists():
            duplicate_blob = True
            if blob_path.stat().st_size != size or _sha256_path(blob_path) != digest:
                raise RuntimeError("existing blob checksum mismatch")
            if delete_source and src.resolve(strict=False) != blob_path.resolve(strict=False):
                src.unlink(missing_ok=True)
        else:
            try:
                with open(src, "rb") as source_handle:
                    os.fsync(source_handle.fileno())
            except OSError:
                logger.debug("vault source fsync failed before atomic artifact move", exc_info=True)
            if delete_source:
                try:
                    src.replace(blob_path)
                except OSError:
                    _copyfile_atomic(src, blob_path)
                    src.unlink(missing_ok=True)
            else:
                _copyfile_atomic(src, blob_path)
            blob_written = True

        if blob_path.stat().st_size != size or _sha256_path(blob_path) != digest:
            raise RuntimeError("checksum mismatch after blob move")

        sidecar_meta = {
            **metadata,
            "original_artifact_id": artifact_id,
            "blob_path": relative_to_vault(blob_path, root),
            "sha256": digest,
            "file_size": size,
        }
        sidecar = write_artifact_sidecar(
            source=source,
            artifact_kind=artifact_kind,
            file_path=str(blob_path),
            metadata=sidecar_meta,
            file_size=size,
            sha256=digest,
            root=root,
        )
        if not sidecar.ok:
            return AtomicArtifactResult(
                ok=False,
                partial=True,
                source=source,
                artifact_id=artifact_id,
                artifact_kind=artifact_kind,
                sha256=digest,
                file_size=size,
                path=blob_path,
                relative_path=relative_to_vault(blob_path, root),
                blob_path=blob_path,
                blob_relative_path=relative_to_vault(blob_path, root),
                sidecar=sidecar,
                duplicate_blob=duplicate_blob,
                error=f"sidecar write failed: {sidecar.error}",
            )

        result = AtomicArtifactResult(
            ok=True,
            partial=False,
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            path=blob_path,
            relative_path=relative_to_vault(blob_path, root),
            blob_path=blob_path,
            blob_relative_path=relative_to_vault(blob_path, root),
            sidecar=sidecar,
            duplicate_blob=duplicate_blob,
        )
        if db_writer is None:
            return result
        try:
            db_writer(result)
        except Exception as exc:
            return replace(result, ok=False, partial=True, error=f"db write failed: {exc}")
        return replace(result, db_recorded=True)
    except Exception as exc:
        return AtomicArtifactResult(
            ok=False,
            partial=blob_written or blob_path.exists(),
            source=source,
            artifact_id=artifact_id,
            artifact_kind=artifact_kind,
            sha256=digest,
            file_size=size,
            path=blob_path if blob_path.exists() else None,
            relative_path=relative_to_vault(blob_path, root) if blob_path.exists() else None,
            blob_path=blob_path if blob_path.exists() else None,
            blob_relative_path=relative_to_vault(blob_path, root) if blob_path.exists() else None,
            duplicate_blob=duplicate_blob,
            error=str(exc),
        )


def write_artifact_sidecar(
    *,
    source: str,
    artifact_kind: str,
    file_path: str,
    metadata: dict | None = None,
    file_size: int | None = None,
    sha256: str | None = None,
    root: Path = VAULT_ROOT,
) -> SidecarResult:
    """Write a sidecar for non-media artifacts such as raw/metadata JSON."""
    if not SIDECARS_ENABLED:
        return SidecarResult(enabled=False, ok=True)
    try:
        metadata = metadata or {}
        ensure_vault_available(root)
        path = Path(file_path)
        stat = path.stat()
        size = int(stat.st_size)
        if file_size is not None and int(file_size) != size:
            raise ValueError(f"file_size mismatch: expected {file_size}, got {size}")
        normalized_sha = str(sha256 or "").strip().lower()
        sha = normalized_sha if _SHA256_RE.match(normalized_sha) else _sha256_path(path)
        rel = relative_to_vault(path, root)
        artifact_id = f"{source}:{rel or path.name}"
        now = datetime.now(timezone.utc)
        sidecar_path = sidecar_path_for_artifact(
            source=source,
            artifact_kind=artifact_kind,
            artifact_id=artifact_id,
            collected_at=now,
            root=root,
        )
        payload = {
            "schema_version": 1,
            "artifact_kind": artifact_kind,
            "artifact_id": artifact_id,
            "source": source,
            "ingest_path": metadata.get("ingest_path"),
            "collection_priority": metadata.get("collection_priority"),
            "file": {
                "path": rel,
                "absolute_path": str(path),
                "size": size,
                "sha256": sha,
            },
            "timestamps": {
                "collected_at": now.isoformat(),
            },
            "raw_payload": _raw_payload_reference(metadata),
            "provenance": _sidecar_provenance(metadata),
            "metadata": metadata,
            "rebuild": _rebuild_contract(
                metadata,
                default_required_fields=("source", "artifact_kind", "file.path", "file.size", "file.sha256"),
            ),
        }
        _atomic_write_json(sidecar_path, payload)
        return SidecarResult(
            enabled=True,
            ok=True,
            path=sidecar_path,
            relative_path=relative_to_vault(sidecar_path, root),
        )
    except Exception as exc:
        return SidecarResult(enabled=True, ok=False, error=str(exc))


def write_raw_payload(
    *,
    source: str,
    artifact_id: str,
    payload: Any,
    metadata: dict | None = None,
    target_tables: list[str] | None = None,
    extension: str = "json",
    root: Path = VAULT_ROOT,
) -> RawPayloadResult:
    """Persist a raw API/browser/message/route payload under the vault raw tree."""
    try:
        ensure_vault_available(root)
        now = datetime.now(timezone.utc)
        ext = _raw_payload_extension(extension)
        path = raw_payload_path(
            source=source,
            artifact_id=artifact_id,
            extension=ext,
            collected_at=now,
            root=root,
        )
        uncompressed_size = _atomic_write_raw_payload(path, payload, extension=ext)
        meta = dict(metadata or {})
        meta["raw_payload"] = True
        if ext.endswith(".gz"):
            meta["compression"] = "gzip"
            meta["uncompressed_size"] = uncompressed_size
        if target_tables is not None:
            meta["rebuild_target_tables"] = target_tables
        meta.setdefault(
            "rebuild_required_fields",
            ["source", "artifact_kind", "file.path", "file.size", "file.sha256"],
        )
        meta["artifact_id"] = artifact_id
        sidecar = write_artifact_sidecar(
            source=source,
            artifact_kind="raw_payload",
            file_path=str(path),
            metadata=meta,
            file_size=path.stat().st_size,
            root=root,
        )
        return RawPayloadResult(
            ok=sidecar.ok,
            path=path,
            relative_path=relative_to_vault(path, root),
            sidecar=sidecar,
            error=sidecar.error,
        )
    except Exception as exc:
        return RawPayloadResult(ok=False, error=str(exc))


def write_media_sidecar(
    *,
    source: str,
    entity_id: str,
    entity_name: str,
    content_type: str,
    content_id: str,
    filename: str,
    file_path: str,
    file_size: int | None,
    width: int | None,
    height: int | None,
    sha256: str | None,
    source_url: str | None,
    metadata: dict | None,
    ingest_path: str | None,
    kind: str | None,
    root: Path = VAULT_ROOT,
) -> SidecarResult:
    """Write one JSON sidecar for a stored media artifact.

    Sidecars are intentionally source-occurrence records, not physical blob
    dedupe records. If the same sha256 appears through three sources, all three
    occurrences can have their own sidecar while sharing one physical blob.
    """
    if not SIDECARS_ENABLED:
        return SidecarResult(enabled=False, ok=True)
    try:
        metadata = metadata or {}
        ensure_vault_available(root)
        now = datetime.now(timezone.utc)
        sidecar_path = sidecar_path_for_media(source=source, content_id=content_id, collected_at=now, root=root)
        blob_path = None
        if sha256 and _SHA256_RE.match(str(sha256).strip()):
            blob_path = blob_path_for_sha256(sha256, extension=Path(filename or "").suffix, root=root)
        payload = {
            "schema_version": 1,
            "artifact_kind": "media",
            "artifact_id": f"{source}:{content_id}",
            "source": source,
            "ingest_path": ingest_path,
            "collection_priority": metadata.get("collection_priority"),
            "entity": {
                "id": entity_id,
                "name": entity_name,
            },
            "content": {
                "type": content_type,
                "kind": kind or "post",
                "id": content_id,
                "filename": filename,
                "source_url": source_url,
                "caption": metadata.get("caption"),
                "text": metadata.get("text"),
            },
            "file": {
                "path": relative_to_vault(file_path, root),
                "absolute_path": str(file_path) if file_path else None,
                "size": file_size,
                "width": width,
                "height": height,
                "sha256": sha256,
                "blob_path": relative_to_vault(blob_path, root) if blob_path else None,
                "blob_absolute_path": str(blob_path) if blob_path else None,
            },
            "timestamps": {
                "collected_at": now.isoformat(),
                "posted_at": metadata.get("posted_at") or metadata.get("timestamp"),
                "discovered_at": metadata.get("discovered_at"),
            },
            "raw_payload": {
                **_raw_payload_reference(metadata),
            },
            "provenance": {
                **_sidecar_provenance(metadata),
                "partial": False,
            },
            "metadata": metadata,
            "rebuild": _rebuild_contract(
                metadata,
                default_target_tables=["media_items"],
                default_required_fields=_MEDIA_REBUILD_REQUIRED_FIELDS,
            ),
        }
        validation_errors = validate_sidecar_payload(payload)
        if validation_errors:
            raise ValueError(f"invalid sidecar payload: {', '.join(validation_errors)}")
        _atomic_write_json(sidecar_path, payload)
        return SidecarResult(
            enabled=True,
            ok=True,
            path=sidecar_path,
            relative_path=relative_to_vault(sidecar_path, root),
        )
    except Exception as exc:
        return SidecarResult(enabled=True, ok=False, error=str(exc))
