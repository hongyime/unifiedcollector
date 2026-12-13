"""The profile-probe anchor must not look like extra services."""
from __future__ import annotations

from scripts.verify_env_split import parse_compose

_PROBES = (
    "SNAPCHAT_PROBE_ENABLED",
    "AIRBNB_PROBE_ENABLED",
    "BLUESKY_PROBE_ENABLED",
    "PINTEREST_PROBE_ENABLED",
)


def test_profile_anchor_is_applied_to_the_consolidated_service() -> None:
    env_files, inline_env = parse_compose()
    assert "volumes" not in env_files
    assert "depends_on" not in env_files
    assert "env_file" not in env_files
    assert "collector" not in env_files
    assert any(entry.endswith("common.env") for entry in env_files["collector_profiles"])
    for probe in _PROBES:
        assert probe in inline_env["collector_profiles"]
