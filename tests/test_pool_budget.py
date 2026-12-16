"""T02: live compose pool budget guard — Sigma-maxima + reserve <= 160."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "pool_inventory", Path(__file__).resolve().parent.parent / "scripts" / "pool_inventory.py"
)
pi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pi)

COMPOSE = Path(__file__).resolve().parent.parent / "docker" / "docker-compose.yml"


def _inventory() -> dict:
    return pi.inventory_from_compose(COMPOSE.read_text(encoding="utf-8"))


def test_sigma_is_sum_of_entry_maxima() -> None:
    inv = _inventory()
    assert inv["sigma_max"] == sum(e["max"] for e in inv["entries"])


def test_every_service_is_accounted_for() -> None:
    # Fails when a new service appears outside the inventory scope rules —
    # extend pool_inventory coverage instead of letting it stay uncapped.
    assert _inventory()["uncovered"] == []


def test_sigma_plus_reserve_within_budget() -> None:
    status = pi.budget_status(_inventory()["sigma_max"])
    assert status["sigma_plus_reserve"] <= 160
    assert status["within_budget"] is True
