"""The four profile probes run in one consolidated container (T06)."""
from __future__ import annotations

import re
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[2] / "docker" / "docker-compose.yml"
_SOURCES = ("snapchat", "airbnb", "bluesky", "pinterest")


def _service_block(name: str) -> str:
    text = COMPOSE.read_text(encoding="utf-8")
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.M | re.S)
    assert match is not None, name
    return match.group(1)


def test_profile_probes_share_one_consolidated_service() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    block = _service_block("collector_profiles")
    assert "python -m src.collectors.profile_only_runner\n" in block
    assert "--source" not in block
    for source in _SOURCES:
        assert f"{source.upper()}_PROBE_ENABLED:" in block
        assert f"collector_{source}:" not in text


def test_consolidated_service_uses_the_shared_anchor() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    common_match = re.search(r"^x-collector-common: &collector-common\n(.*?)(?=^\S|\Z)", text, re.M | re.S)
    match = re.search(
        r"^x-profile-probe: &profile-probe\n(.*?)(?=^\S|\Z)",
        text,
        re.M | re.S,
    )
    assert common_match is not None
    assert match is not None
    common = common_match.group(1)
    anchor = match.group(1)
    assert "image: unifiedcollector-collector:latest" in common
    assert "mem_limit: 192m" in anchor
    assert "./env/common.env" in anchor
    assert "PROBE_ENABLED" not in anchor
    block = _service_block("collector_profiles")
    assert "<<: *profile-probe" in block
    assert "mem_limit: 768m" in block
    assert "image:" not in block
