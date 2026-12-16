"""Isolated restore drill for pg_dump backups (T14).

Restores the newest (or --dump) backup into a throwaway database
(uc_restore_drill_*), verifies checksum against the backup manifest,
smokes the restored schema + fingerprint row counts, spot-checks that
sampled media files exist under the media root, then drops the drill DB.
The production database is never targeted: the drill DB name must carry
the uc_restore_drill_ prefix and must differ from POSTGRES_DB.

Exit 0 only when every check passes; failures print a JSON verdict with
recorded reasons. PG_RESTORE_CMD overrides the pg_restore executable
(shlex-split; used by tests/ops to run inside a utility container).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import time

try:
    import asyncpg
except ImportError:  # pragma: no cover — asyncpg is required
    print("[pg_restore_drill] asyncpg not installed", file=sys.stderr)
    sys.exit(2)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from src.core.vault_sweep import _resolve_media_path  # noqa: E402

DEFAULT_BACKUP_DIR = pathlib.Path("/media/sg-ultra/unifiedcollector/backups/db")
DRILL_PREFIX = "uc_restore_drill_"
DURATION_TARGET_SECONDS = 3600


def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_checksum(dump_path: pathlib.Path, manifest: dict) -> tuple[bool, str]:
    expected = str(manifest.get("sha256") or "")
    if not expected:
        return False, "missing_checksum"
    actual = _sha256_file(dump_path)
    if actual != expected:
        return False, f"checksum_mismatch expected={expected} actual={actual}"
    return True, "ok"


def assert_safe_target(drill_db: str, prod_db: str) -> None:
    if drill_db == prod_db:
        raise ValueError(f"refusing to target production database {prod_db!r}")
    if not drill_db.startswith(DRILL_PREFIX):
        raise ValueError(f"drill database must start with {DRILL_PREFIX!r}: {drill_db!r}")


def disk_space_ok(path: pathlib.Path, required_bytes: int) -> bool:
    return shutil.disk_usage(path.parent).free >= required_bytes


def compare_counts(manifest_after: dict, drill_counts: dict) -> list[str]:
    mismatches = []
    for table, expected in sorted((manifest_after or {}).items()):
        if not isinstance(expected, int) or expected < 0:
            continue
        actual = drill_counts.get(table)
        if actual != expected:
            mismatches.append(f"{table}: manifest={expected} drill={actual}")
    return mismatches


def _admin_dsn(admin_db: str = "postgres") -> str:
    user = os.environ.get("POSTGRES_USER", "collector")
    password = os.environ.get("POSTGRES_PASSWORD", "")
    host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
    port = os.environ.get("POSTGRES_HOST_PORT", "5433")
    return f"postgresql://{user}:{password}@{host}:{port}/{admin_db}"


def _latest_dump(backup_dir: pathlib.Path) -> pathlib.Path | None:
    if not backup_dir.exists():
        return None
    dumps = sorted(backup_dir.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    return dumps[0] if dumps else None


async def _smoke(drill_db: str, manifest: dict, media_root: pathlib.Path, sample_limit: int) -> dict:
    conn = await asyncpg.connect(_admin_dsn(drill_db))
    try:
        migrations = await conn.fetchval("SELECT count(*) FROM schema_migrations")
        tables = await conn.fetchval(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'"
        )
        counts: dict[str, int] = {}
        for table in (manifest.get("row_counts_after") or {}):
            try:
                counts[table] = int(await conn.fetchval(f"SELECT count(*) FROM {table}"))
            except Exception:
                counts[table] = -1
        media_paths = await conn.fetch(
            "SELECT file_path FROM media_items WHERE file_path <> '' "
            "ORDER BY collected_at DESC LIMIT $1",
            sample_limit,
        )
    finally:
        await conn.close()

    media_checked = 0
    media_missing = 0
    for record in media_paths:
        resolved = _resolve_media_path(record["file_path"], media_root)
        if resolved is None:
            continue
        media_checked += 1
        if not resolved.is_file():
            media_missing += 1

    return {
        "migrations_applied": int(migrations or 0),
        "public_tables": int(tables or 0),
        "count_mismatches": compare_counts(manifest.get("row_counts_after") or {}, counts),
        "media_checked": media_checked,
        "media_missing": media_missing,
    }


def _run_restore(dump_path: pathlib.Path, drill_db: str, env: dict) -> tuple[int, str]:
    cmd = shlex.split(os.getenv("PG_RESTORE_CMD", "pg_restore"))
    args = [*cmd, "--no-owner", "--no-privileges", "--dbname", drill_db]
    # docker-exec style commands cannot see host paths: pipe the dump in.
    if "docker" in cmd[:2]:
        with dump_path.open("rb") as fh:
            proc = subprocess.run(args, env=env, stdin=fh, capture_output=True, text=True)
    else:
        proc = subprocess.run([*args, str(dump_path)], env=env, capture_output=True, text=True)
    return proc.returncode, (proc.stderr or proc.stdout or "").strip()[-500:]


async def run_drill(args) -> dict:
    started = time.monotonic()
    reasons: list[str] = []
    backup_dir = pathlib.Path(args.backup_dir)
    dump_path = pathlib.Path(args.dump) if args.dump else _latest_dump(backup_dir)
    prod_db = os.environ.get("POSTGRES_DB", "unifiedcollector")
    drill_db = args.db_name or f"{DRILL_PREFIX}{int(time.time())}"
    report: dict = {
        "status": "fail",
        "dump": str(dump_path) if dump_path else None,
        "drill_db": drill_db,
        "reasons": reasons,
        "duration_target_seconds": DURATION_TARGET_SECONDS,
    }

    try:
        assert_safe_target(drill_db, prod_db)
    except ValueError as exc:
        reasons.append(f"unsafe_target: {exc}")
        report["duration_seconds"] = round(time.monotonic() - started, 1)
        return report

    if dump_path is None or not dump_path.is_file():
        reasons.append("dump_missing")
        report["duration_seconds"] = round(time.monotonic() - started, 1)
        return report

    manifest_path = dump_path.with_suffix(".manifest.json")
    manifest: dict = {}
    if not manifest_path.is_file():
        reasons.append("manifest_missing")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            reasons.append(f"manifest_unreadable: {type(exc).__name__}")
    report["manifest"] = str(manifest_path)

    if manifest:
        ok, detail = verify_checksum(dump_path, manifest)
        report["checksum_ok"] = ok
        if not ok:
            reasons.append(detail)

    size_bytes = dump_path.stat().st_size
    report["dump_size_bytes"] = size_bytes
    if not disk_space_ok(dump_path, int(size_bytes * 1.5)):
        reasons.append("low_disk")

    if reasons:
        report["duration_seconds"] = round(time.monotonic() - started, 1)
        return report

    admin = await asyncpg.connect(_admin_dsn("postgres"))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{drill_db}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{drill_db}"')
    finally:
        await admin.close()

    try:
        env = {**os.environ, "PGPASSWORD": os.environ.get("POSTGRES_PASSWORD", "")}
        rc, detail = _run_restore(dump_path, drill_db, env)
        report["restore_exit"] = rc
        if rc != 0:
            reasons.append(f"restore_exit_{rc}: {detail}")
        else:
            media_root = pathlib.Path(
                args.media_root or os.getenv("COLLECTOR_VAULT_ROOT") or "/media"
            )
            smoke = await _smoke(drill_db, manifest, media_root, args.media_sample_limit)
            report["smoke"] = smoke
            if smoke["migrations_applied"] <= 0:
                reasons.append("smoke_no_migrations")
            if smoke["public_tables"] <= 10:
                reasons.append("smoke_too_few_tables")
            reasons.extend(f"count_mismatch {m}" for m in smoke["count_mismatches"])
            if smoke["media_missing"] > 0:
                reasons.append(f"missing_media:{smoke['media_missing']}")
    finally:
        if not args.keep_db:
            admin = await asyncpg.connect(_admin_dsn("postgres"))
            try:
                await admin.execute(f'DROP DATABASE IF EXISTS "{drill_db}" WITH (FORCE)')
            finally:
                await admin.close()

    report["status"] = "pass" if not reasons else "fail"
    report["duration_seconds"] = round(time.monotonic() - started, 1)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated pg_restore drill (never targets prod)")
    parser.add_argument("--dump", default="", help="dump file (default: newest in --backup-dir)")
    parser.add_argument("--backup-dir", default=os.getenv("BACKUP_DIR", str(DEFAULT_BACKUP_DIR)))
    parser.add_argument("--db-name", default="", help=f"drill DB (must start with {DRILL_PREFIX})")
    parser.add_argument("--media-root", default="")
    parser.add_argument("--media-sample-limit", type=int, default=20)
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args()
    report = asyncio.run(run_drill(args))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
