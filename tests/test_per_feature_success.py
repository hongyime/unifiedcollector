"""T16: per-feature success mapper against a hand-counted junitxml fixture."""

import importlib.util
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "per_feature_success",
    Path(__file__).resolve().parent.parent / "scripts" / "per_feature_success.py",
)
pfs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pfs)

FIXTURE = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="11" failures="1" errors="1" skipped="2">
  <testcase classname="tests.collectors.test_github" name="test_a" file="tests/collectors/test_github.py"/>
  <testcase classname="tests.collectors.test_github" name="test_b" file="tests/collectors/test_github.py"/>
  <testcase classname="tests.collectors.test_github" name="test_c" file="tests/collectors/test_github.py"/>
  <testcase classname="tests.collectors.test_github" name="test_d" file="tests/collectors/test_github.py"><failure message="boom">tb</failure></testcase>
  <testcase classname="tests.collectors.test_github" name="test_e" file="tests/collectors/test_github.py"><skipped message="skip">s</skipped></testcase>
  <testcase classname="tests.collectors.test_telegram" name="test_t1" file="tests/collectors/test_telegram.py"/>
  <testcase classname="tests.collectors.test_telegram" name="test_t2" file="tests/collectors/test_telegram.py"/>
  <testcase classname="tests.extension.test_e2e_contract" name="test_e2e" file="tests/extension/test_e2e_contract.py"><error message="err">tb</error></testcase>
  <testcase classname="tests.test_watchdog_freshness" name="test_w1" file="tests/test_watchdog_freshness.py"><skipped message="s">s</skipped></testcase>
  <testcase classname="tests.test_watchdog_freshness" name="test_w2" file="tests/test_watchdog_freshness.py"/>
  <testcase classname="tests.test_something_unmapped" name="test_u1" file="tests/test_something_unmapped.py"/>
</testsuite></testsuites>
"""


def _summarize_fixture(tmp_path):
    path = tmp_path / "results.xml"
    path.write_text(FIXTURE, encoding="utf-8")
    loaded = pfs.load_cases(path)
    return loaded, pfs.summarize([(fp, pfs._case_outcome(c)) for fp, c in loaded])


def test_per_feature_rates_match_hand_counted_fixture(tmp_path):
    _loaded, summary = _summarize_fixture(tmp_path)
    features = summary["features"]

    github = features["A GitHub"]
    assert github["passed"] == 3 and github["failed"] == 1 and github["skipped"] == 1
    assert github["rate"] == 0.75  # skipped excluded from the denominator

    telegram = features["C Telegram"]
    assert telegram["passed"] == 2 and telegram["failed"] == 0
    assert telegram["rate"] == 1.0

    extension = features["B MV3 extension"]
    assert extension["passed"] == 0 and extension["failed"] == 1
    assert extension["rate"] == 0.0

    watchdog = features["D Scheduler / Watchdog"]
    assert watchdog["passed"] == 1 and watchdog["skipped"] == 1
    assert watchdog["rate"] == 1.0

    assert features["? Unmapped"]["passed"] == 1
    assert summary["total"] == {"passed": 7, "failed": 2, "skipped": 2}


def test_main_writes_per_file_and_summary(tmp_path):
    junit = tmp_path / "results.xml"
    junit.write_text(FIXTURE, encoding="utf-8")
    out_dir = tmp_path / "out"
    rc = pfs.main([str(junit), "--out-dir", str(out_dir)])
    assert rc == 0

    summary = json.loads((out_dir / "per-feature-summary.json").read_text(encoding="utf-8"))
    assert summary["total"]["passed"] == 7

    per_file = sorted(p.name for p in (out_dir / "per-file").glob("*.xml"))
    assert per_file == [
        "tests_collectors_test_github.py.xml",
        "tests_collectors_test_telegram.py.xml",
        "tests_extension_test_e2e_contract.py.xml",
        "tests_test_something_unmapped.py.xml",
        "tests_test_watchdog_freshness.py.xml",
    ]


def test_feature_mapping_categories():
    assert pfs.feature_for_file("tests/collectors/test_youtube.py") == ("A", "YouTube")
    assert pfs.feature_for_file("tests/bridges/test_ingest.py") == ("B", "Ingest bridge")
    assert pfs.feature_for_file("tests/scheduler/test_wa_pairing_alert.py") == (
        "C", "WhatsApp lifecycle")
    assert pfs.feature_for_file("tests/test_pool_budget.py") == (
        "D", "Postgres + migrations (pool budget)")
    assert pfs.feature_for_file("tests/unknown_thing.py") == ("?", "Unmapped")
