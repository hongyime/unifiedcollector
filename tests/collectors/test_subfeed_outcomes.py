"""T05: per-subfeed outcome records — primary success != overall complete."""

from unittest.mock import AsyncMock, patch

import pytest

from src.core.base_collector import (
    BaseCollector,
    SubfeedOutcome,
    aggregate_overall_status,
)


class _FakeCollector(BaseCollector):
    SOURCE_NAME = "fake"

    async def collect(self, targets):  # pragma: no cover - never run here
        return None

    async def download_media(self, item):  # pragma: no cover - never run here
        return None


def _collector() -> _FakeCollector:
    # Bypass __init__ (checkpoint/drive wiring); record API lazy-inits state.
    return object.__new__(_FakeCollector)


def test_aggregate_complete_without_errors():
    assert aggregate_overall_status([]) == "complete"
    assert aggregate_overall_status([
        SubfeedOutcome("primary", "success"),
        SubfeedOutcome("transcripts", "empty_valid", "no_vtt_returned"),
    ]) == "complete"


def test_aggregate_partial_when_any_subfeed_errors():
    assert aggregate_overall_status({
        "primary": SubfeedOutcome("primary", "success"),
        "transcripts": SubfeedOutcome("transcripts", "error", "bot_wall_or_invalid_cookies"),
    }) == "partial"


def test_record_latest_wins_and_zero_item_valid_is_not_error():
    collector = _collector()
    collector.record_subfeed_outcome("primary", "success")
    collector.record_subfeed_outcome("transcripts", "error", "bot_wall_or_invalid_cookies")
    assert collector.overall_run_status() == "partial"

    collector.record_subfeed_outcome("transcripts", "empty_valid", "empty_after_parse")
    assert collector.overall_run_status() == "complete"
    assert collector.subfeed_outcomes["transcripts"].status == "empty_valid"


def test_invalid_subfeed_status_rejected():
    collector = _collector()
    with pytest.raises(ValueError):
        collector.record_subfeed_outcome("transcripts", "fine")


@pytest.mark.asyncio
async def test_notify_payload_separates_primary_and_transcript_failure(monkeypatch):
    monkeypatch.setenv("COLLECTOR_NOTIFY_SUMMARIES", "1")
    collector = _collector()
    collector.record_subfeed_outcome("primary", "success")
    collector.record_subfeed_outcome("transcripts", "error", "bot_wall_or_invalid_cookies")

    with patch(
        "src.notifications.alerts.notify_collection_summary", new=AsyncMock()
    ) as notify:
        await collector._notify_run_summary(3)

    notify.assert_awaited_once()
    source, payload = notify.await_args.args
    assert source == "fake"
    assert payload["collected"] == 3
    assert payload["overall_status"] == "partial"
    assert payload["subfeeds"]["primary"] == {"status": "success", "detail": ""}
    assert payload["subfeeds"]["transcripts"] == {
        "status": "error", "detail": "bot_wall_or_invalid_cookies",
    }


@pytest.mark.asyncio
async def test_notify_payload_unchanged_without_outcomes(monkeypatch):
    monkeypatch.setenv("COLLECTOR_NOTIFY_SUMMARIES", "1")
    collector = _collector()
    with patch(
        "src.notifications.alerts.notify_collection_summary", new=AsyncMock()
    ) as notify:
        await collector._notify_run_summary(7)
    assert notify.await_args.args[1] == {"collected": 7}
