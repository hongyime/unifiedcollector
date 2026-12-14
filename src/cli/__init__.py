"""CLI subcommand registration for unifiedcollector.

This package splits the 22 argparse subcommands that historically lived in
``src/main.py`` into small, cohesive modules under ``src/cli/commands/``.
Each module exposes:

* ``register(subparsers)`` — attaches its subparsers to the top-level parser.
* ``HANDLERS`` — a ``{command_name: callable(args)}`` dispatch dict. Handlers
  may be sync or async; the top-level dispatcher runs coroutines with
  ``asyncio.run``.

``register_all(subparsers)`` walks every command module, registers its
subparsers, and returns the merged dispatch dict for ``src/main.py`` to use.
"""
from __future__ import annotations

from src.cli.commands import (
    auto_seed,
    backfill_discovered_links,
    core_ops,
    coverage,
    handoff_freshness,
    media_repair,
    optional_rollout,
    realtime,
    rebuild,
    recon,
    schedule_target,
    verified_exclusion,
)

_MODULES = [
    core_ops,
    coverage,
    handoff_freshness,
    recon,
    optional_rollout,
    realtime,
    rebuild,
    media_repair,
    backfill_discovered_links,
    schedule_target,
    verified_exclusion,
    auto_seed,
]


def register_all(subparsers) -> dict:
    """Register every command group and return the merged dispatch dict."""
    handlers: dict = {}
    for mod in _MODULES:
        mod.register(subparsers)
        handlers.update(mod.HANDLERS)
    return handlers


__all__ = ["register_all"]
