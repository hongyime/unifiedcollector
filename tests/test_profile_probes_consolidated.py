"""T06: profile probes run as one consolidated compose service."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OLD_SERVICES = {"collector_snapchat", "collector_airbnb", "collector_bluesky", "collector_pinterest"}


def _services():
    doc = yaml.safe_load((ROOT / "docker" / "docker-compose.yml").read_text())
    return doc["services"]


def test_single_consolidated_profile_service():
    services = _services()
    assert OLD_SERVICES.isdisjoint(services)
    svc = services["collector_profiles"]
    assert svc["container_name"] == "unifiedcollector_collector_profiles"
    assert "--source" not in svc["command"]
    assert svc["mem_limit"] == "768m"
    env = svc["environment"]
    for key in (
        "SNAPCHAT_PROBE_ENABLED",
        "AIRBNB_PROBE_ENABLED",
        "BLUESKY_PROBE_ENABLED",
        "PINTEREST_PROBE_ENABLED",
        "BLUESKY_STREAM_CANARY_ENABLED",
    ):
        assert key in env, key


def test_watchdog_expected_services_match_compose():
    from src.watchdog.freshness import EXPECTED_COMPOSE_SERVICES

    assert "collector_profiles" in EXPECTED_COMPOSE_SERVICES
    assert OLD_SERVICES.isdisjoint(EXPECTED_COMPOSE_SERVICES)
