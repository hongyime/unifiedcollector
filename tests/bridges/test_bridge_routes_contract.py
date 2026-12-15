"""Route-table contract between the MV3 extension and browser_ingest.

The extension (extension/src/background/browser_upload.ts) hardcodes
paths under /social/*; this test fails if build_app() drops or renames
any of them. No server/startup hooks run: build_app() only wires the
router, so no database is touched.
"""
from src.bridges.browser_ingest.app import build_app

EXPECTED_PATHS = {
    "/health",
    "/social/targets",
    "/social/ingest",
    "/social/ingest-upload",
    "/social/ingest-upload-binary",
    "/social/browser-media-candidates",
    "/social/native-scrape-target",
    "/social/native-scrape",
    "/social/discover",
    "/social/target-status",
    "/social/posts",
    "/social/comments",
    "/social/users",
    "/social/profile",
    "/social/seed",
    "/social/browser-heartbeat",
    "/social/strava-route-queue",
    "/social/strava-streams",
    "/ig/targets",
    "/ig/ingest",
    "/ig/discover",
}


def test_core_bridge_routes_registered():
    app = build_app()
    paths = {resource.canonical for resource in app.router.resources()}
    missing = EXPECTED_PATHS - paths
    assert not missing, f"bridge routes missing: {sorted(missing)}"
