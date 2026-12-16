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


def test_compute_verdict_go_and_no_go_paths():
    good = [
        {"spike_max_heartbeat_age_s": 45, "prod_db_conns": 70},
        {"spike_max_heartbeat_age_s": 60, "prod_db_conns": 82},
        {"spike_max_heartbeat_age_s": None, "prod_db_conns": 66},
    ]
    verdict = spike.compute_verdict(good, 0.99, isolation_events=1)
    assert verdict["spike_heartbeat_coverage"] == 1.0
    assert verdict["peak_prod_db_conns"] == 82
    assert verdict["peak_conns_lt_100"] is True
    assert verdict["freshness_within_10pct"] is True
    assert verdict["verdict"] == "GO"

    overloaded = [dict(good[0], prod_db_conns=140)]
    verdict = spike.compute_verdict(overloaded, 0.99, isolation_events=1)
    assert verdict["peak_conns_lt_100"] is False
    assert verdict["verdict"] == "NO-GO"

    no_isolation = spike.compute_verdict(good, 0.99, isolation_events=0)
    assert no_isolation["verdict"] == "NO-GO"

    stale = [{"spike_max_heartbeat_age_s": 900, "prod_db_conns": 50}]
    verdict = spike.compute_verdict(stale, 0.99, isolation_events=1)
    assert verdict["freshness_within_10pct"] is False
    assert verdict["verdict"] == "NO-GO"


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
