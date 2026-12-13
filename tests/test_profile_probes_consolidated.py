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
        "DATABASE_URL",
        "COLLECTOR_STARTUP_DELAY_SECONDS",
        "COLLECTOR_VAULT_ROOT",
        "PROFILE_ROUND_ROBIN_INTERVAL_SECONDS",
        "NATIVE_PUBLIC_DISCOVERY_ENABLED",
        "SNAPCHAT_PROBE_ENABLED",
        "SNAPCHAT_NATIVE_ENABLED",
        "SNAPCHAT_FOLLOW_EDGE_ALLOWLIST",
        "SNAPCHAT_PROBE_NATIVE_PUBLIC_DISCOVERY_ENABLED",
        "AIRBNB_PROBE_ENABLED",
        "AIRBNB_NATIVE_ENABLED",
        "AIRBNB_PUBLIC_API_KEY",
        "BLUESKY_PROBE_ENABLED",
        "BLUESKY_STREAM_CANARY_ENABLED",
        "BLUESKY_STREAM_CANARY_INTERVAL_SECONDS",
        "PINTEREST_PROBE_ENABLED",
        "PINTEREST_NATIVE_ENABLED",
        "PINTEREST_PROBE_NATIVE_PUBLIC_DISCOVERY_ENABLED",
    ):
        assert key in env, key


def test_watchdog_expected_services_match_compose():
    from src.watchdog.freshness import EXPECTED_COMPOSE_SERVICES

    assert "collector_profiles" in EXPECTED_COMPOSE_SERVICES
    assert OLD_SERVICES.isdisjoint(EXPECTED_COMPOSE_SERVICES)
