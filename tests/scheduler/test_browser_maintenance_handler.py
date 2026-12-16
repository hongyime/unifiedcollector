"""Browser maintenance handler: writes dashboard status/audit JSON from CDP."""
import asyncio
import json
from types import SimpleNamespace

from src.scheduler.handlers.browser_maintenance import BrowserMaintenanceHandler


def _ctx(tmp_env):
    return SimpleNamespace(get_env_int=lambda name, default, min_value=0: default)


def _setup_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_TAB_MAINTENANCE_STATUS_PATH", str(tmp_path / "status.json"))
    monkeypatch.setenv("BROWSER_TAB_AUDIT_RESULT_PATH", str(tmp_path / "audit.json"))
    monkeypatch.setenv("UC_CHROME_CDP_URL", "http://cdp.test:9223")


async def test_handler_records_ok_and_audit(monkeypatch, tmp_path):
    from src.scheduler.handlers import browser_maintenance as mod

    _setup_paths(monkeypatch, tmp_path)

    async def fake_tabs(url):
        return [
            {"type": "page", "url": "https://www.instagram.com/p/x"},
            {"type": "page", "url": "https://www.tiktok.com/@u/video/1"},
            {"type": "service_worker", "url": "chrome-extension://x/sw.js"},
        ]

    monkeypatch.setattr(mod, "_fetch_tabs", fake_tabs)
    handler = BrowserMaintenanceHandler()
    await handler.run(_ctx(None))
    status = json.loads((tmp_path / "status.json").read_text())
    audit = json.loads((tmp_path / "audit.json").read_text())
    assert status["state"] == "ok"
    assert status["last_terminal_state"] == "ok"
    assert audit["tab_budget"]["ok"] is True
    assert audit["tab_budget"]["counts"]["per_platform"] == {"instagram": 1, "tiktok": 1}


async def test_handler_records_cdp_unavailable(monkeypatch, tmp_path):
    from src.scheduler.handlers import browser_maintenance as mod

    _setup_paths(monkeypatch, tmp_path)

    async def boom(url):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(mod, "_fetch_tabs", boom)
    handler = BrowserMaintenanceHandler()
    await handler.run(_ctx(None))
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["state"] == "cdp_unavailable"
    assert status["last_terminal_state"] == "cdp_unavailable"
    assert not (tmp_path / "audit.json").exists()


def test_handler_interval_gate(monkeypatch, tmp_path):
    import src.scheduler.handlers.browser_maintenance as mod

    handler = BrowserMaintenanceHandler()
    ctx = _ctx(None)
    # _last_run starts at 0.0, so the gate compares against monotonic() — on a
    # freshly booted CI runner monotonic can be < the interval and the first
    # should_run would read False. Pin the baseline explicitly instead.
    handler._last_run = mod._time.monotonic() - 10_000
    assert asyncio.run(handler.should_run(ctx)) is True
    handler._last_run = mod._time.monotonic()  # interval not elapsed
    assert asyncio.run(handler.should_run(ctx)) is False
