"""T13: recon observation provenance storage + module run summary."""

from pathlib import Path
from unittest.mock import patch

import pytest

from src.core import recon_spiderfoot as rs


class _FakeConn:
    def __init__(self, target_rows):
        self._target_rows = target_rows
        self.executemany_calls = []

    async def fetch(self, sql, *args):
        return self._target_rows

    async def executemany(self, sql, params):
        self.executemany_calls.append((sql, list(params)))


TARGET_A = "11111111-1111-1111-1111-111111111111"
TARGET_B = "22222222-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_store_observations_writes_provenance_on_every_row():
    conn = _FakeConn([
        {"id": TARGET_A, "target_type": "domain", "target_value": "example.com",
         "source": "x", "scope_json": {"platform": "x", "platform_user_id": "42"}},
        {"id": TARGET_B, "target_type": "email", "target_value": "a@b.example",
         "source": "instagram", "scope_json": {}},
    ])
    rows = [
        {"target_id": TARGET_A, "module": "sfp_dnsresolve", "observation_type": "domain",
         "value": "example.com", "confidence": 90, "raw_json": {"type": "domain_name"}},
        {"target_id": TARGET_B, "module": "ghunt", "observation_type": "email",
         "value": "a@b.example", "confidence": 80, "raw_json": {"type": "email"}},
        {"target_id": TARGET_B, "module": "maigret", "observation_type": "username",
         "value": "someuser", "confidence": 70, "raw_json": {},
         "evidence_ref": "https://example.com/someuser", "method": "maigret-cli"},
    ]

    written = await rs._store_observations(conn, rows)
    assert written == 3

    (sql, params), = conn.executemany_calls
    for column in ("source", "run_at", "method", "evidence_ref", "scope_label"):
        assert column in sql
    assert "source = EXCLUDED.source" in sql
    assert "evidence_ref = EXCLUDED.evidence_ref" in sql

    # (target, module, type, value, hash, confidence, raw, source, method, evidence, scope)
    assert params[0][7:] == ("spiderfoot", "sfp_dnsresolve", "example.com", "authorized")
    assert params[1][7:] == ("ghunt", "ghunt", "a@b.example", "unknown")
    assert params[2][7:] == (
        "maigret", "maigret-cli", "https://example.com/someuser", "unknown",
    )
    # Identity enrichment still lands in raw_json alongside provenance.
    assert '"platform": "x"' in params[0][6]


def test_summarize_completed_run_marks_modules_succeeded():
    with patch.object(rs, "load_policy", return_value={"paid_or_uncertain_modules_excluded": ["b"]}):
        summary = rs.summarize_run_modules({"status": "completed", "modules": ["a", "b"]})
    assert summary["succeeded"] == ["a", "b"]
    assert summary["failed"] == []
    assert summary["counts"] == {"succeeded": 2, "failed": 0, "skipped": 0}
    assert summary["modules"]["a"] == {"status": "succeeded", "metered": False}
    assert summary["modules"]["b"]["metered"] is True


def test_summarize_ghunt_failed_and_skipped_outcomes():
    failed = rs.summarize_run_modules({"status": "failed", "engine": "ghunt"})
    assert failed["failed"] == ["ghunt"]
    skipped = rs.summarize_run_modules({"status": "skipped", "engine": "ghunt"})
    assert skipped["skipped"] == ["ghunt"]


def test_format_report_includes_module_summary_counts():
    from src.recon_spiderfoot_service import format_report

    report = {
        "status": "completed", "observations": 5, "modules": ["a", "b"],
        "module_summary": {"counts": {"succeeded": 2, "failed": 0, "skipped": 1}},
    }
    text = format_report(report)
    assert "modules_ok=2 failed=0 skipped=1" in text


def test_provenance_migration_adds_all_columns():
    sql = (
        Path(__file__).resolve().parent.parent
        / "src/db/migrations/20261216_add_recon_provenance.sql"
    ).read_text(encoding="utf-8")
    for column in ("source", "run_at", "method", "evidence_ref", "scope_label"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
