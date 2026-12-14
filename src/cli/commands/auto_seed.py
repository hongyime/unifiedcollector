"""auto-seed-targets: discover collection targets from existing rows."""

from src.core.auto_target_seed import run_auto_seed
from src.db.connection import close_pool, get_pool


def register(subparsers):
    p = subparsers.add_parser(
        "auto-seed-targets",
        help="Auto-find collection targets from social_users/follow_edges and add missing rows",
    )
    p.add_argument("--dry-run", action="store_true", help="Count candidates without inserting")
    p.add_argument("--limit", type=int, default=200, help="Per-source cap (default 200)")


async def _run(args):
    pool = await get_pool()
    try:
        counts = await run_auto_seed(pool, dry_run=args.dry_run, per_source_limit=args.limit)
        print({"dry_run": args.dry_run, "counts": counts})
    finally:
        await close_pool()


HANDLERS = {"auto-seed-targets": _run}

__all__ = ["register", "HANDLERS"]
