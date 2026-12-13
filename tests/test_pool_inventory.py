"""T01: pool inventory parsing + budget math (offline fixtures)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "pool_inventory", Path(__file__).resolve().parent.parent / "scripts" / "pool_inventory.py"
)
pi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pi)

FIXTURE = """
services:
  postgres:
    image: pgvector/pgvector:pg16
  collector_alpha:
    <<: *collector-common
    environment:
      DB_POOL_MAX_SIZE: "8"
  collector_beta:
    command: python -m src.main worker --source beta
    environment:
      DB_POOL_MAX_SIZE: "${BETA_POOL_MAX:-3}"
  collector_gamma:
    command: python -m src.main worker --source gamma
  collector_profiles:
    command: python -m src.collectors.profile_only_runner
  wa-bridge-1:
    command: node server.js
  dashboard:
    command: python -m src.dashboard.main
  node_worker:
    command: node worker.js

volumes:
  pgdata:
  sessions_data:
"""


def test_inventory_sigma_and_sources():
    inv = pi.inventory_from_compose(FIXTURE)
    by_name = {e["service"]: e for e in inv["entries"]}
    assert by_name["collector_alpha"]["max"] == 8
    assert by_name["collector_alpha"]["max_source"] == "explicit"
    assert by_name["collector_beta"]["max"] == 3
    assert by_name["collector_beta"]["max_source"] == "var-default"
    assert by_name["collector_gamma"]["max"] == pi.DEFAULT_MAX
    assert by_name["collector_gamma"]["max_source"] == "default"
    assert by_name["collector_profiles"]["max"] == 4
    assert by_name["collector_profiles"]["max_source"] == "runner-code"
    assert by_name["dashboard"]["max"] == pi.DEFAULT_MAX
    assert inv["sigma_max"] == 8 + 3 + pi.DEFAULT_MAX + 4 + pi.DEFAULT_MAX
    assert "wa-bridge-1" not in by_name
    assert "node_worker" in inv["uncovered"]
    assert "pgdata" not in inv["all_services"] and "sessions_data" not in inv["all_services"]


def test_summarize_samples_peak():
    rows = [
        {"total": 10, "by_application": {"a": 6, "b": 4}},
        {"total": 25, "by_application": {"a": 20, "b": 5}},
        {"total": 12, "by_application": {"a": 1}},
    ]
    summary = pi.summarize_samples(rows)
    assert summary["samples"] == 3
    assert summary["peak_total"] == 25
    assert summary["peak_by_application"] == {"a": 20, "b": 5}


def test_budget_status_boundary():
    assert pi.budget_status(130, reserve=30)["within_budget"] is True
    assert pi.budget_status(131, reserve=30)["within_budget"] is False


def test_parse_pool_value_forms():
    assert pi.parse_pool_value("7", 5) == (7, "explicit")
    assert pi.parse_pool_value("${X:-9}", 5) == (9, "var-default")
    assert pi.parse_pool_value("${X}", 5) == (5, "unresolved-var")
    assert pi.parse_pool_value(None, 5) == (5, "default")
