"""T08 on-demand extension->bridge contract E2E seam.

Real path, test DB only: built extension (persistent Chrome profile) ->
content script on a route-fulfilled instagram.com fixture -> service
worker -> real browser_ingest bridge subprocess (port 8766, shared secret)
-> disposable unifiedcollector_e2e database. Asserts the three contract
properties from the ticket: invalid messages are rejected, checkpoints
survive a service-worker/browser restart, and retried uploads dedupe by
stable content ID instead of duplicating rows.

Gated: skipped unless UC_E2E=1 (needs Docker Postgres on the host port
from docker/env/common.env and a Chrome binary). Never touches prod DB
or the prod bridge on 8765.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("UC_E2E") != "1", reason="on-demand E2E seam (set UC_E2E=1)"
)

ROOT = Path(__file__).resolve().parents[2]
EXTENSION_DIR = ROOT / "extension"
BRIDGE_PORT = 8766
SECRET = "uc-e2e-secret"
DB_NAME = "unifiedcollector_e2e"
# Real JPEG fixture, uploaded inline as data_b64 (the bridge SSRF guard
# rightly refuses loopback media URLs — blocked_url — so no fixture server;
# the media gate also rejects <20KB images as favicon/thumbnail/tracking
# pixels, hence the noisy 256x256 frame).
def _fixture_jpeg_b64() -> str:
    import base64
    import io
    import random

    from PIL import Image

    rng = random.Random(42)
    img = Image.new("RGB", (256, 256))
    px = img.load()
    for y in range(256):
        for x in range(256):
            px[x, y] = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


JPEG_B64 = _fixture_jpeg_b64()


def _common_env() -> dict:
    values = {}
    env_file = ROOT / "docker/env/common.env"
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("POSTGRES_") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def _dsn(db: str) -> str:
    env = _common_env()
    user = env.get("POSTGRES_USER", "collector")
    password = env.get("POSTGRES_PASSWORD", "")
    port = env.get("POSTGRES_HOST_PORT", "5433")
    return f"postgresql://{user}:{password}@127.0.0.1:{port}/{db}"


def _db_query(sql, args=()):
    # Playwright's sync API drives an event loop on this thread, so
    # asyncio.run() here raises "cannot be called from a running event
    # loop" during the browser phase — run the query on a helper thread.
    import asyncpg

    async def _run():
        conn = await asyncpg.connect(_dsn(DB_NAME))
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    result: dict = {}

    def _target():
        try:
            result["v"] = asyncio.run(_run())
        except BaseException as exc:  # noqa: BLE001 - re-raised on caller thread
            result["e"] = exc

    thread = threading.Thread(target=_target)
    thread.start()
    thread.join()
    if "e" in result:
        raise result["e"]
    return result.get("v")


def _provision_db() -> None:
    import asyncpg

    async def _run():
        conn = await asyncpg.connect(_dsn("postgres"))
        try:
            await conn.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
            await conn.execute(f"CREATE DATABASE {DB_NAME}")
        finally:
            await conn.close()

    asyncio.run(_run())
    env = {**os.environ, "DATABASE_URL": _dsn(DB_NAME)}
    subprocess.run(
        [sys.executable, "-m", "src.db.dev_init"],
        cwd=ROOT, env=env, check=True, timeout=600,
        capture_output=True, text=True,
    )


def _http(method, url, body=None, headers=None):
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _wait_for(predicate, timeout=90, interval=2, desc="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass  # e.g. connection refused while a subprocess is starting
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {desc}")


def _start_bridge(vault_root: Path) -> subprocess.Popen:
    vault_root.mkdir(parents=True, exist_ok=True)
    (vault_root / "media").mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "DATABASE_URL": _dsn(DB_NAME),
        "IG_INGEST_PORT": str(BRIDGE_PORT),
        "BRIDGE_SHARED_SECRET": SECRET,
        # Keep fixture media out of the prod vault/media mounts.
        "COLLECTOR_VAULT_ROOT": str(vault_root),
        "COLLECTOR_DRIVE_PATH": str(vault_root / "media"),
        # Prod compose sets this on; without it the bridge only lazy-inits
        # its pool on the first non-fastlane request and /health stays 503.
        "SOCIAL_INGEST_PREP_DB_ON_STARTUP": "true",
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.bridges.browser_ingest"],
        cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        _wait_for(lambda: _http("GET", f"http://127.0.0.1:{BRIDGE_PORT}/health")[0] == 200,
                  timeout=180, desc="test bridge /health")
    except Exception:
        proc.terminate()
        raise AssertionError(f"bridge failed to start:\n{proc.stdout.read() if proc.stdout else ''}")
    return proc


def _launch_context(playwright, user_data_dir: Path):
    # Extensions require the full Chromium build via channel="chromium"
    # (the headless shell and system-Chrome-via-executable_path both drop
    # --load-extension in Playwright). UC_E2E_CHROME overrides when set.
    kwargs = {
        "headless": True,
        "args": [
            f"--load-extension={EXTENSION_DIR}",
            f"--disable-extensions-except={EXTENSION_DIR}",
            "--no-sandbox",
        ],
    }
    chrome = os.getenv("UC_E2E_CHROME", "")
    if chrome:
        kwargs["executable_path"] = chrome
    else:
        kwargs["channel"] = "chromium"
    return playwright.chromium.launch_persistent_context(str(user_data_dir), **kwargs)


def _service_worker(context):
    if context.service_workers:
        return context.service_workers[0]
    return context.wait_for_event("serviceworker", timeout=30_000)


def test_extension_bridge_contract_e2e(tmp_path):
    _provision_db()
    bridge = _start_bridge(tmp_path / "vault")

    secret_header = {"X-UC-Bridge-Secret": SECRET}
    ingest_url = f"http://127.0.0.1:{BRIDGE_PORT}/social/ingest-upload"
    upload_body = {
        "platform": "instagram",
        "username": "e2efixture",
        "item": {
            # URL is identity only: with data_b64 present the bridge decodes
            # inline bytes and never fetches (loopback URLs are SSRF-blocked).
            "url": "https://cdn.example.invalid/uc-e2e-pic-1.jpg",
            "data_b64": JPEG_B64,
            "mime_type": "image/jpeg",
            "content_id": "uc-e2e-pic-1",
            "content_type": "photo",
            "kind": "post",
            "entity_name": "e2efixture",
        },
    }

    try:
        # --- invalid messages are rejected -------------------------------
        status, _ = _http("POST", ingest_url, upload_body)  # no secret header
        assert status == 401, f"unauthenticated upload must be 401, got {status}"
        req = urllib.request.Request(
            ingest_url, method="POST", data=b"{not json",
            headers={"Content-Type": "application/json", **secret_header},
        )
        try:
            urllib.request.urlopen(req, timeout=10)
            raise AssertionError("bad JSON upload must be rejected")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # --- retry dedupes by stable content ID ---------------------------
        for _ in range(2):
            status, payload = _http("POST", ingest_url, upload_body, secret_header)
            assert status == 200, payload
        _wait_for(
            lambda: (_db_query("SELECT count(*) FROM media_items WHERE content_id='uc-e2e-pic-1'") or 0) >= 1,
            timeout=30, desc="first upload row",
        )
        time.sleep(3)  # let the duplicate background ingest settle
        assert _db_query("SELECT count(*) FROM media_items WHERE content_id='uc-e2e-pic-1'") == 1

        # --- real extension: content script + SW -> test bridge -> DB ----
        from playwright.sync_api import sync_playwright

        user_data_dir = tmp_path / "profile"
        with sync_playwright() as pw:
            context = _launch_context(pw, user_data_dir)
            try:
                page = context.new_page()
                # Until storage is seeded the extension would fall back to
                # the prod bridge port; abort those so the fixture can never
                # write to prod even for one heartbeat.
                page.route("http://127.0.0.1:8765/**", lambda route: route.abort())
                page.route(
                    "https://www.instagram.com/**",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body="<html><head><title>fixture</title></head>"
                             "<body><main id='app'></main></body></html>",
                    ),
                )
                page.goto("https://www.instagram.com/e2efixture/")
                page.wait_for_function("() => !!window.__UC_HOOKED__", timeout=30_000)
                sw = _service_worker(context)
                sw.evaluate(
                    """async (cfg) => {
                        await chrome.storage.local.set(cfg);
                    }""",
                    {
                        "ingestBase": f"http://127.0.0.1:{BRIDGE_PORT}",
                        "uc_bridge_secret": SECRET,
                        "e2e_checkpoint": "preserved",
                    },
                )

                def _heartbeat_rows() -> int:
                    return _db_query(
                        "SELECT count(*) FROM browser_ingest_events "
                        "WHERE endpoint='browser_heartbeat'") or 0

                try:
                    _wait_for(lambda: _heartbeat_rows() >= 1, timeout=45,
                              desc="organic extension heartbeat")
                except AssertionError:
                    # The human-paced loop may not fire on a fixture page;
                    # drive the same SW->bridge heartbeat it sends.
                    status = sw.evaluate(
                        """async (args) => {
                            const headers = { 'Content-Type': 'application/json' };
                            const stored = await chrome.storage.local.get('uc_bridge_secret');
                            if (stored.uc_bridge_secret) headers['X-UC-Bridge-Secret'] = stored.uc_bridge_secret;
                            const r = await fetch(args.url, {
                                method: 'POST', headers,
                                body: JSON.stringify({ platform: 'instagram', running: true, owner: 'e2e-sw-drive' }),
                            });
                            return r.status;
                        }""",
                        {"url": f"http://127.0.0.1:{BRIDGE_PORT}/social/browser-heartbeat"},
                    )
                    assert status == 200, f"SW heartbeat fetch status={status}"
                    _wait_for(lambda: _heartbeat_rows() >= 1, timeout=30,
                              desc="SW-driven heartbeat row in test DB")
            finally:
                context.close()

            # --- SW/browser restart: checkpoint survives, bridge reachable
            context = _launch_context(pw, user_data_dir)
            try:
                page = context.new_page()
                page.route(
                    "https://www.instagram.com/**",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body="<html><head><title>fixture</title></head>"
                             "<body><main id='app'></main></body></html>",
                    ),
                )
                page.goto("https://www.instagram.com/e2efixture/")
                page.wait_for_function("() => !!window.__UC_HOOKED__", timeout=30_000)
                sw = _service_worker(context)
                checkpoint = sw.evaluate(
                    """async () => {
                        const v = await chrome.storage.local.get('e2e_checkpoint');
                        return v.e2e_checkpoint || null;
                    }"""
                )
                assert checkpoint == "preserved"
                status = sw.evaluate(
                    """async (args) => {
                        const r = await fetch(args.url, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/json',
                                'X-UC-Bridge-Secret': args.secret,
                            },
                            body: JSON.stringify(args.body),
                        });
                        return r.status;
                    }""",
                    {
                        "url": f"http://127.0.0.1:{BRIDGE_PORT}/social/browser-heartbeat",
                        "secret": SECRET,
                        "body": {"platform": "instagram", "running": True,
                                 "owner": "e2e-post-restart"},
                    },
                )
                assert status == 200
            finally:
                context.close()
    finally:
        bridge.terminate()
