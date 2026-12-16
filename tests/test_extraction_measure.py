"""T09: extraction measurement helpers (fixture determinism, streamed worker, report)."""

import hashlib
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from scripts.extraction_measure import (
    _FixtureHandler,
    _run_streamed,
    build_report,
    fixture_bytes,
)


def test_fixture_bytes_are_deterministic():
    assert fixture_bytes(1024) == fixture_bytes(1024)
    assert len(fixture_bytes(2048)) == 2048


def test_streamed_worker_produces_identical_bytes(tmp_path):
    payload = fixture_bytes(256 * 1024)
    _FixtureHandler.payload = payload
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/fixture.mp4"
        metrics = _run_streamed(url, tmp_path)
    finally:
        server.shutdown()

    assert metrics["output_size"] == len(payload)
    assert metrics["output_sha256"] == hashlib.sha256(payload).hexdigest()
    assert metrics["temp_after_bytes"] == len(payload)


def test_build_report_contains_table_and_verdict():
    runs = [
        {"mode": "current", "peak_rss_mb": 70.0, "temp_after_bytes": 100, "seconds": 1.0,
         "output_sha256": "abc"},
        {"mode": "streamed", "peak_rss_mb": 30.0, "temp_after_bytes": 100, "seconds": 0.1,
         "output_sha256": "abc"},
    ]
    report = build_report(runs, 100, "abc")
    assert "| current | 70.0 |" in report
    assert "| streamed | 30.0 |" in report
    assert "ADOPT for the direct-media download stage" in report


def test_build_report_keep_current_on_hash_mismatch():
    runs = [
        {"mode": "current", "peak_rss_mb": 70.0, "temp_after_bytes": 100, "seconds": 1.0,
         "output_sha256": "abc"},
        {"mode": "streamed", "peak_rss_mb": 10.0, "temp_after_bytes": 100, "seconds": 0.1,
         "output_sha256": "different"},
    ]
    report = build_report(runs, 100, "abc")
    assert "KEEP CURRENT" in report
