"""T19: spike harness pure helpers + short isolation probe."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "single_runtime_spike",
    Path(__file__).resolve().parent.parent / "scripts" / "single_runtime_spike.py",
)
spike = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(spike)


def test_parse_docker_stats_line_units():
    assert spike.parse_docker_stats_line(
        '{"Name":"unifiedcollector_collector_search","MemUsage":"12.5MiB / 1GiB"}'
    ) == {"name": "unifiedcollector_collector_search", "mem_mb": 12.5}
    assert spike.parse_docker_stats_line(
        '{"Name":"x","MemUsage":"1.5GiB / 8GiB"}'
    )["mem_mb"] == 1536.0
    assert spike.parse_docker_stats_line("not json") is None
    assert spike.parse_docker_stats_line('{"Name":"x","MemUsage":"bogus"}') is None


def test_probe_isolation_kill_one_siblings_continue():
    result = spike.probe_isolation(
        ("src-a", "src-b", "src-c"), warmup=0.8, observe=1.2
    )
    assert result["victim_stopped"] is True
    assert result["survivors_continued"] == {"src-b": True, "src-c": True}
    assert result["isolation_ok"] is True
    assert result["spike_rss_mb_children"] > 0


def test_thresholds_mark_long_run_items_not_measured():
    baseline = {"containers": [], "total_mem_mb": 100.0, "measured": True}
    probe = {"victim": "src-a", "victim_stopped": True,
             "survivors_continued": {"src-b": True}, "isolation_ok": True,
             "spike_rss_mb_children": 42.0}
    thresholds = spike.evaluate_thresholds(baseline, probe)
    assert thresholds["stall_isolation"]["status"] == "pass"
    assert thresholds["freshness_within_10pct"]["status"] == "not_measured"
    assert thresholds["peak_conns_lt_100"]["status"] == "not_measured"

    report = spike.build_report(baseline, probe)
    assert "NO-GO for cutover yet" in report
    assert "7-day" in report
