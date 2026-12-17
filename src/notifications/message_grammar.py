"""Shared Telegram message grammar for operator-facing messages.

The collector and the analyzer both post into the same Prawn Hub group topics,
so the message shape is a shared convention: a bold ``AREA · STATE`` title with
an optional leading symbol, a few ``Label: value`` fact rows, an ``Attention``
line only when a human must act, an optional ``Next`` line (or action buttons),
and exactly one destination link as the last line. Long lists end with
``…and N more`` instead of being silently truncated.
"""
from __future__ import annotations

import os
from typing import Callable, Iterable

# State symbols. Meaning always also appears as words in the title.
SYMBOL_HEALTHY = "●"
SYMBOL_ATTENTION = "!"
SYMBOL_FAILURE = "×"
SYMBOL_REVIEW = "↔"
SYMBOL_DIGEST = "▣"

DASHBOARD_URL_DEFAULT = "http://localhost:8700"


def title(area: str, state: str, *, symbol: str = SYMBOL_ATTENTION) -> str:
    """Bold ``AREA · STATE`` title line; never emoji-only meaning."""
    return f"{symbol} <b>{area} · {state}</b>"


def dashboard_url() -> str:
    """Operator-facing dashboard URL used by the trailing destination link."""
    return os.getenv("DASHBOARD_URL", "").strip() or DASHBOARD_URL_DEFAULT


def open_line(surface: str = "dashboard", url: str | None = None) -> str:
    """The single destination link that ends a message."""
    return f"Open {surface}: {url or dashboard_url()}"


def more(total: int, shown: int) -> str:
    """``…and N more`` marker for a capped list, or ``""`` when nothing was cut."""
    hidden = int(total) - int(shown)
    return f"…and {hidden:,} more" if hidden > 0 else ""


def capped(rows: Iterable, fmt: Callable, limit: int) -> list[str]:
    """Format at most ``limit`` rows, then a ``…and N more`` marker if truncated."""
    rows = list(rows or [])
    lines = [fmt(row) for row in rows[:limit]]
    suffix = more(len(rows), len(lines))
    if suffix:
        lines.append(suffix)
    return lines
