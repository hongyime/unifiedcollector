"""Per-feature success instrument (T16): map junitxml testcases to features.

Reads a pytest junitxml file, groups testcases by their source file,
maps files to proposal Phase-0 features (A Headless/API, B Browser,
C Messaging/Recon, D Core/Ops), writes per-file junitxml artifacts plus
a per-feature summary JSON, and prints a table. Rates are
pass/(pass+fail); skipped are reported separately and never counted as
pass. Exit 0 unless the input cannot be parsed — instrumentation must
never mask the test verdict itself.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Ordered specific -> general; first prefix match wins.
FEATURE_RULES: tuple[tuple[str, str, str], ...] = (
    ("tests/collectors/test_subfeed_outcomes", "A", "Subfeed outcomes (A1)"),
    ("tests/collectors/test_github", "A", "GitHub"),
    ("tests/collectors/test_youtube", "A", "YouTube"),
    ("tests/collectors/test_strava", "A", "Strava"),
    ("tests/collectors/test_search", "A", "Search"),
    ("tests/collectors/test_website", "A", "Website"),
    ("tests/collectors/test_tiktok", "A", "TikTok headless"),
    ("tests/collectors/test_lemon8", "A", "Lemon8"),
    ("tests/collectors/test_instagram", "A", "Instagram headless"),
    ("tests/extension/", "B", "MV3 extension"),
    ("tests/bridges/", "B", "Ingest bridge"),
    ("tests/collectors/test_native", "B", "Native Playwright scrape"),
    ("tests/test_profile", "B", "Profile-only probes"),
    ("tests/collectors/test_telegram", "C", "Telegram"),
    ("tests/collectors/test_whatsapp", "C", "WhatsApp"),
    ("tests/scheduler/test_wa_pairing", "C", "WhatsApp lifecycle"),
    ("tests/collectors/test_beeper", "C", "Beeper/Matrix"),
    ("tests/test_recon", "C", "Recon SpiderFoot/Maigret/GHunt + Exposure"),
    ("tests/collectors/test_exposure", "C", "Recon SpiderFoot/Maigret/GHunt + Exposure"),
    ("tests/test_pool", "D", "Postgres + migrations (pool budget)"),
    ("tests/test_vault_sweep", "D", "Media vault/sidecars"),
    ("tests/test_pg_restore_drill", "D", "Backup/restore drill"),
    ("tests/test_watchdog", "D", "Scheduler / Watchdog"),
    ("tests/scheduler/", "D", "Scheduler / Watchdog"),
    ("tests/core/", "D", "Core/Ops"),
    ("tests/db", "D", "Postgres + migrations"),
    ("tests/tools/test_compose", "D", "Core/Ops"),
)

UNMAPPED = ("?", "Unmapped")


def feature_for_file(file_path: str) -> tuple[str, str]:
    normalized = file_path.replace("\\", "/")
    for prefix, category, feature in FEATURE_RULES:
        if normalized.startswith(prefix):
            return category, feature
    return UNMAPPED


def _file_from_classname(classname: str) -> str:
    # pytest junit classname is the dotted module path, e.g.
    # tests.collectors.test_github -> tests/collectors/test_github.py
    parts = [p for p in classname.split(".") if p]
    if not parts:
        return "unknown.py"
    return "/".join(parts) + ".py"


def _case_outcome(case: ET.Element) -> str:
    for child in case:
        if child.tag == "skipped":
            return "skipped"
        if child.tag in ("failure", "error"):
            return "failed"
    return "passed"


def summarize(cases: list[tuple[str, str]]) -> dict:
    """cases: (file_path, outcome) -> per-feature summary dict."""
    features: dict[str, dict] = {}
    totals = {"passed": 0, "failed": 0, "skipped": 0}
    for file_path, outcome in cases:
        category, feature = feature_for_file(file_path)
        key = f"{category} {feature}"
        entry = features.setdefault(
            key, {"category": category, "feature": feature,
                  "passed": 0, "failed": 0, "skipped": 0, "rate": None}
        )
        entry[outcome] += 1
        totals[outcome] += 1
    for entry in features.values():
        denom = entry["passed"] + entry["failed"]
        entry["rate"] = round(entry["passed"] / denom, 4) if denom else None
    return {"total": totals, "features": features}


def load_cases(junit_path: Path) -> list[tuple[str, ET.Element]]:
    tree = ET.parse(junit_path)
    cases = []
    for case in tree.getroot().iter("testcase"):
        file_path = _file_from_classname(case.get("classname", ""))
        cases.append((file_path, case))
    return cases


def write_per_file(cases: list[tuple[str, ET.Element]], out_dir: Path) -> list[Path]:
    by_file: dict[str, list[ET.Element]] = {}
    for file_path, case in cases:
        by_file.setdefault(file_path, []).append(case)
    per_file_dir = out_dir / "per-file"
    per_file_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for file_path, file_cases in sorted(by_file.items()):
        suite = ET.Element("testsuite", {
            "name": file_path,
            "tests": str(len(file_cases)),
            "failures": str(sum(1 for c in file_cases if _case_outcome(c) == "failed")),
            "errors": "0",
            "skipped": str(sum(1 for c in file_cases if _case_outcome(c) == "skipped")),
        })
        for case in file_cases:
            suite.append(case)
        root = ET.Element("testsuites")
        root.append(suite)
        target = per_file_dir / (re.sub(r"[^A-Za-z0-9_.-]+", "_", file_path) + ".xml")
        ET.ElementTree(root).write(target, encoding="utf-8", xml_declaration=True)
        written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-feature success instrument (T16)")
    parser.add_argument("junitxml", help="pytest junitxml input file")
    parser.add_argument("--out-dir", default="per-feature-output")
    args = parser.parse_args(argv)

    junit_path = Path(args.junitxml)
    try:
        loaded = load_cases(junit_path)
    except Exception as exc:
        print(f"per-feature instrument: cannot parse {junit_path}: {exc}", file=sys.stderr)
        return 2

    cases = [(fp, _case_outcome(case)) for fp, case in loaded]
    summary = summarize(cases)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_per_file(loaded, out_dir)
    (out_dir / "per-feature-summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8"
    )

    print(f"{'feature':<52} pass  fail  skip  rate")
    for key in sorted(summary["features"]):
        entry = summary["features"][key]
        rate = "n/a" if entry["rate"] is None else f"{entry['rate']:.2f}"
        print(f"{key:<52} {entry['passed']:<5} {entry['failed']:<5} {entry['skipped']:<5} {rate}")
    total = summary["total"]
    print(f"{'TOTAL':<52} {total['passed']:<5} {total['failed']:<5} {total['skipped']:<5}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
