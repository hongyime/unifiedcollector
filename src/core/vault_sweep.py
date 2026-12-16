"""Read-only media-vault integrity sweep (T15).

Compares media_items rows against vault bytes and reports missing,
corrupt (size/sha256 mismatch, zero-byte), pathless rows, and orphan
files. Strictly read-only: no deletes, no repairs — repair stays the
operator-invoked media_sidecar_repair tool's job.

Hashing every blob on a multi-TB vault is expensive, so the sweep can cap
how many files it hashes (--hash-limit); rows beyond the cap that pass
existence/size checks are reported as unverified_hash rather than ok.
The orphan walk is likewise capped (--max-scan-files).

Usage: DATABASE_URL=... python -m src.core.vault_sweep [--vault-root PATH]
       [--hash-limit N] [--max-scan-files N]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable

_SHA256_HEX_RE = re.compile(r"^[a-fA-F0-9]{64}$")


def _resolve_media_path(value: Any, root: Path) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized_root = root.resolve(strict=False)
    if text.startswith("/vault/") and normalized_root.as_posix() != "/vault":
        return normalized_root / text.removeprefix("/vault/")
    path = Path(text)
    if path.is_absolute():
        return path
    return normalized_root / path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sweep_rows(
    rows: Iterable[dict[str, Any]],
    root: Path,
    *,
    hash_limit: int | None = None,
    max_scan_files: int | None = None,
) -> dict[str, Any]:
    """Sweep in-memory media_items-shaped rows against the vault tree."""
    root = Path(root)
    missing_ids: list[str] = []
    corrupt_ids: list[str] = []
    zero_byte_ids: list[str] = []
    no_path_ids: list[str] = []
    unverified_hash = 0
    referenced: set[Path] = set()
    ok = 0
    hashed = 0
    scanned = 0

    for row in rows:
        scanned += 1
        row_id = str(row.get("id"))
        resolved = _resolve_media_path(row.get("file_path"), root)
        if resolved is None:
            no_path_ids.append(row_id)
            continue
        referenced.add(resolved)
        if not resolved.is_file():
            missing_ids.append(row_id)
            continue
        size = resolved.stat().st_size
        if size == 0:
            zero_byte_ids.append(row_id)
            corrupt_ids.append(row_id)
            continue
        expected_size = row.get("file_size")
        if expected_size is not None and int(expected_size) != size:
            corrupt_ids.append(row_id)
            continue
        expected_sha = str(row.get("sha256") or "").strip().lower()
        if expected_sha and _SHA256_HEX_RE.match(expected_sha):
            if hash_limit is not None and hashed >= hash_limit:
                unverified_hash += 1
                ok += 1
                continue
            hashed += 1
            if _sha256_file(resolved) != expected_sha:
                corrupt_ids.append(row_id)
                continue
        ok += 1

    orphans: list[str] = []
    orphan_truncated = False
    files_scanned = 0
    if root.is_dir():
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            files_scanned += 1
            if max_scan_files is not None and files_scanned > max_scan_files:
                orphan_truncated = True
                break
            if path not in referenced:
                try:
                    orphans.append(path.relative_to(root).as_posix())
                except ValueError:
                    orphans.append(str(path))

    return {
        "rows_scanned": scanned,
        "ok": ok,
        "missing_ids": missing_ids,
        "corrupt_ids": corrupt_ids,
        "zero_byte_ids": zero_byte_ids,
        "no_path_ids": no_path_ids,
        "unverified_hash": unverified_hash,
        "hashed": hashed,
        "orphans": orphans,
        "orphan_truncated": orphan_truncated,
        "files_scanned": files_scanned,
    }


async def sweep(pool, root: Path, *, hash_limit: int | None = None, max_scan_files: int | None = None) -> dict[str, Any]:
    """Load media_items rows from Postgres and sweep them (read-only)."""
    async with pool.acquire() as conn:
        records = await conn.fetch(
            "SELECT id::text AS id, file_path, file_size, sha256 FROM media_items"
        )
    rows = [dict(record) for record in records]
    return sweep_rows(rows, Path(root), hash_limit=hash_limit, max_scan_files=max_scan_files)


async def _main_async(args) -> int:
    import asyncpg

    from src.core.vault import VAULT_ROOT

    root = Path(args.vault_root) if args.vault_root else Path(VAULT_ROOT)
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        records = await conn.fetch(
            "SELECT id::text AS id, file_path, file_size, sha256 FROM media_items"
        )
    finally:
        await conn.close()
    report = sweep_rows(
        [dict(record) for record in records],
        root,
        hash_limit=args.hash_limit,
        max_scan_files=args.max_scan_files,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only media-vault integrity sweep")
    parser.add_argument("--vault-root", default="")
    parser.add_argument("--hash-limit", type=int, default=None)
    parser.add_argument("--max-scan-files", type=int, default=200_000)
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    sys.exit(main())
