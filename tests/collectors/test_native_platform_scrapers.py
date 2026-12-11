from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from src.collectors.pinterest import (
    PinterestCollector,
    _PinterestPublicHttpError,
    _contains_private_marker,
    _fetch_pinterest_html,
    _load_pinterest_storage_state,
    _pinterest_page_kind,
    _retry_after_seconds as _pinterest_retry_after_seconds,
    _same_pinterest_page_kind,
    _verified_board_link_conflict,
)
from src.collectors import pinterest as pinterest_mod
from src.collectors import snapchat as snapchat_mod
from src.collectors.native_platform_scrape import (
    _FOLLOWED_HANDLE_SEED_SQL,
    _PINTEREST_PIN_DETAIL_SEED_SQL,
    _SEED_QUERIES,
    quarantine_unfollowed_handle_candidates,
    retarget_snapchat_profile_targets,
)
from src.collectors.snapchat import (
    _PublicPageHttpError,
    _allowed_public_page,
    _extract_public_snap_items,
    _retry_after_seconds,
    _snapchat_add_profile_url,
)


def test_pinterest_native_error_code_classifies_playwright_failures():
    assert pinterest_mod._pinterest_native_error_code(
        RuntimeError("Page.goto: Timeout 30000ms exceeded")
    ) == "timeout"
    assert pinterest_mod._pinterest_native_error_code(
        RuntimeError("page.goto: net::ERR_TIMED_OUT at https://www.pinterest.com/")
    ) == "net_err_timed_out"
    assert pinterest_mod._pinterest_native_error_code(
        RuntimeError("page.goto: net::ERR_CONNECTION_RESET")
    ) == "net_err_connection_reset"
    assert pinterest_mod._pinterest_native_error_code(
        RuntimeError("empty_public_page")
    ) == "empty_public_page"


def test_pinterest_cookie_snapshot_filters_to_pinterest_domain(tmp_path):
    snapshot = tmp_path / "cookies.json"
    snapshot.write_text(json.dumps({"cookies": [
        {"name": "session", "value": "cookie-value", "domain": ".pinterest.com", "path": "/", "secure": True},
        {"name": "other", "value": "ignored", "domain": ".example.com", "path": "/"},
    ]}), encoding="utf-8")

    result = _load_pinterest_storage_state(snapshot)

    assert result is not None
    assert [cookie["name"] for cookie in result["cookies"]] == ["session"]


def test_followed_handle_seeder_is_scoped_to_its_own_platform():
    assert "AND f.platform=$1" in _FOLLOWED_HANDLE_SEED_SQL
    assert "f.platform IN (" not in _FOLLOWED_HANDLE_SEED_SQL


@pytest.mark.asyncio
async def test_unfollowed_handle_quarantine_exhausts_only_stale_guesses():
    class Connection:
        def __init__(self):
            self.calls = []

        async def execute(self, query, *args):
            self.calls.append((query, args))

    connection = Connection()

    await quarantine_unfollowed_handle_candidates(connection, "snapchat")

    assert len(connection.calls) == 1
    query, args = connection.calls[0]
    assert args == ("snapchat", 8, [])
    assert "q.status IN ('pending','failed')" in query
    assert "q.status='claimed' AND q.claim_expires_at <= now()" in query
    assert "f.platform=$1 AND f.direction='following'" in query
    assert "LOWER(BTRIM(f.target_username))=LOWER(BTRIM(q.username))" in query

    await quarantine_unfollowed_handle_candidates(connection, "airbnb")
    assert len(connection.calls) == 1


@pytest.mark.asyncio
async def test_unfollowed_handle_quarantine_spares_operator_allowlist(monkeypatch):
    calls = []

    class Connection:
        async def execute(self, query, *args):
            calls.append((query, args))

    monkeypatch.setenv("SNAPCHAT_FOLLOW_EDGE_ALLOWLIST", " @Alpha.One , beta ,")
    await quarantine_unfollowed_handle_candidates(Connection(), "snapchat")
    query, args = calls[0]
    assert args == ("snapchat", 8, ["alpha.one", "beta"])
    assert "LOWER(BTRIM(q.username)) <> ALL($3::text[])" in query


def test_pinterest_cookie_loader_uses_newest_platform_snapshot(tmp_path, monkeypatch):
    (tmp_path / "latest.json").write_text(json.dumps({"cookies": [
        {"name": "session", "value": "effective-old", "domain": ".pinterest.com", "path": "/"},
    ]}), encoding="utf-8")
    (tmp_path / "snapshot_20261015T100000Z.json").write_text(json.dumps({"cookies": [
        {"name": "session", "value": "newer-pinterest", "domain": ".pinterest.com", "path": "/"},
    ]}), encoding="utf-8")
    (tmp_path / "snapshot_20261015T100500Z.json").write_text(json.dumps({"cookies": [
        {"name": "session", "value": "lemon8-only", "domain": ".lemon8-app.com", "path": "/"},
    ]}), encoding="utf-8")
    monkeypatch.setenv("BROWSER_COOKIE_VAULT_DIR", str(tmp_path))

    result = _load_pinterest_storage_state()

    assert result is not None
    assert [cookie["value"] for cookie in result["cookies"]] == ["newer-pinterest"]


def test_pinterest_public_page_parser_extracts_board_and_pin_cards():
    boards, pins = PinterestCollector._parse_native_page(
        "https://www.pinterest.com/alice/travel/",
        {
            "title": "Travel",
            "primary_heading": "Travel",
            "board_header_text": "Travel board 42 pins · 3 followers",
            "description": "Trips and routes",
            "body_text": "Travel board 42 pins",
            "anchors": [
                {
                    "href": "https://www.pinterest.com/pin/12345/",
                    "text": "Mountain route",
                    "image_alt": "Mountain route photo",
                    "image_url": "https://i.pinimg.com/image.jpg",
                    "card_text": "2 repins 4 comments",
                },
                {
                    "href": "https://www.pinterest.com/alice/travel/",
                    "pin_id": "67890",
                    "text": "Coast route",
                    "image_url": "https://i.pinimg.com/coast.jpg",
                },
            ],
        },
    )

    assert boards[0]["pin_count"] == 42
    assert boards[0]["description"] == "Trips and routes"
    assert boards[0]["follower_count"] == 3
    assert {pin["id"] for pin in pins} == {"12345", "67890"}
    assert next(pin for pin in pins if pin["id"] == "12345")["repin_count"] == 2
    assert next(pin for pin in pins if pin["id"] == "12345")["comment_count"] == 4
    assert all(pin["username"] is None for pin in pins)
    assert all(pin["owner_verified"] is False for pin in pins)


def test_pinterest_parser_extracts_pin_cards_without_anchor_links():
    _boards, pins = PinterestCollector._parse_native_page(
        "https://www.pinterest.com/alice/travel/",
        {
            "primary_heading": "Travel",
            "board_header_text": "Travel board 42 pins",
            "body_text": "Travel board 42 pins",
            "pin_cards": [
                {
                    "href": "https://www.pinterest.com/pin/123456789/",
                    "pin_id": "123456789",
                    "membership_links": ["https://www.pinterest.com/alice/travel/"],
                    "image_alt": "Mountain route photo",
                    "image_url": "https://i.pinimg.com/image.jpg",
                },
            ],
        },
    )

    assert len(pins) == 1
    assert pins[0]["id"] == "123456789"
    assert pins[0]["owner_verified"] is True
    assert pins[0]["board_id"] == "alice/travel"


def test_pinterest_parser_skips_explicit_verified_pin_authors_but_keeps_unknown_authors():
    _boards, pins = PinterestCollector._parse_native_page(
        "https://www.pinterest.com/alice/travel/",
        {
            "primary_heading": "Travel",
            "board_header_text": "Travel board 42 pins",
            "pin_cards": [
                {
                    "href": "https://www.pinterest.com/pin/111/",
                    "pin_id": "111",
                    "author_is_verified": True,
                },
                {
                    "href": "https://www.pinterest.com/pin/222/",
                    "pin_id": "222",
                    "author_is_verified": "yes",
                },
                {
                    "href": "https://www.pinterest.com/pin/333/",
                    "pin_id": "333",
                },
                {
                    "href": "https://www.pinterest.com/pin/444/",
                    "pin_id": "444",
                    "author_is_verified": False,
                },
            ],
        },
    )

    assert {pin["id"] for pin in pins} == {"333", "444"}


def test_pinterest_pin_detail_parser_extracts_only_the_requested_pin_fields():
    target = "https://www.pinterest.com/pin/12345/"
    boards, pins = PinterestCollector._parse_native_page(
        target,
        {
            "title": "Mountain route photo",
            "description": "A complete caption for this pin.",
            "pin_detail": {
                "id": "12345",
                "title": "Mountain route photo",
                "description": "A complete caption for this pin.",
                "destination_url": "https://example.org/trail",
                "card_text": "1.2K repins 24 comments",
                "author_is_verified": False,
            },
            "pin_cards": [
                {
                    "href": target,
                    "pin_id": "12345",
                    "image_url": "https://i.pinimg.com/mountain.jpg",
                    "destination_url": "https://example.org/trail",
                    "card_text": "1.2K repins 24 comments",
                    "author_is_verified": False,
                },
                {
                    "href": "https://www.pinterest.com/pin/99999/",
                    "pin_id": "99999",
                    "description": "A recommended pin",
                },
            ],
        },
    )

    assert boards == []
    assert [pin["id"] for pin in pins] == ["12345"]
    pin = pins[0]
    assert pin["description"] == "A complete caption for this pin."
    assert pin["destination_url"] == "https://example.org/trail"
    assert pin["repin_count"] == 1200
    assert pin["comment_count"] == 24
    assert pin["image_url"] == "https://i.pinimg.com/mountain.jpg"
    assert pin["username"] is None
    assert pin["owner_verified"] is False
    assert PinterestCollector._has_public_content(
        ("pin", "12345", None), boards, pins,
    )


def test_pinterest_pin_route_without_rendered_fields_is_not_public_content():
    target = "https://www.pinterest.com/pin/12345/"
    boards, pins = PinterestCollector._parse_native_page(
        target,
        {"title": "Pinterest", "pin_detail": {
            "id": "12345", "pin_id": "12345", "title": "Pinterest",
            "href": target,
        }},
    )

    assert boards == []
    assert len(pins) == 1
    assert not PinterestCollector._has_public_content(
        ("pin", "12345", None), boards, pins,
    )


def test_pinterest_pin_detail_parser_skips_an_explicitly_verified_author():
    _boards, pins = PinterestCollector._parse_native_page(
        "https://www.pinterest.com/pin/12345/",
        {
            "pin_detail": {"id": "12345", "author_is_verified": True},
            "pin_cards": [{
                "href": "https://www.pinterest.com/pin/12345/",
                "pin_id": "12345",
                "author_is_verified": True,
            }],
        },
    )

    assert pins == []


def test_pinterest_pin_detail_seed_uses_only_followed_verified_ownership_and_is_capped():
    sql = _PINTEREST_PIN_DETAIL_SEED_SQL

    assert "JOIN follow_edges f" in sql
    assert "f.platform='pinterest' AND f.direction='following'" in sql
    assert "p.metadata->>'owner_verified'='true'" in sql
    assert "p.description IS NULL" in sql
    assert "p.destination_url IS NULL" in sql
    assert "p.repin_count IS NULL" in sql
    assert "p.comment_count IS NULL" in sql
    assert "pinterest_pin_details" in sql
    assert "LIMIT GREATEST(0, 10 - (" in sql


def test_pinterest_authenticated_details_enrich_only_matching_public_pin_ids():
    public_pins = [{
        "id": "123",
        "username": "alice",
        "owner_verified": True,
        "description": None,
        "destination_url": None,
        "repin_count": None,
        "comment_count": None,
    }]
    authenticated_pins = [
        {
            "id": "123",
            "description": "Publicly matched caption",
            "destination_url": "https://example.org/public",
            "repin_count": 10,
            "comment_count": 2,
        },
        {"id": "999", "description": "Private-only pin"},
    ]

    _boards, pins = PinterestCollector._intersect_public_content(
        [], public_pins, [], authenticated_pins,
    )

    assert len(pins) == 1
    assert pins[0]["id"] == "123"
    assert pins[0]["username"] == "alice"
    assert pins[0]["owner_verified"] is True
    assert pins[0]["description"] == "Publicly matched caption"
    assert pins[0]["destination_url"] == "https://example.org/public"
    assert pins[0]["repin_count"] == 10
    assert pins[0]["comment_count"] == 2


@pytest.mark.asyncio
async def test_pinterest_profile_probe_extracts_following_and_monthly_views(monkeypatch):
    response = type("Response", (), {
        "status_code": 200,
        "url": "https://www.pinterest.com/alice/",
        "text": (
            '{"full_name":"Alice","follower_count":10,"pin_count":20,"board_count":3}'
            "<main>1.2M monthly views · 35 following</main>"
        ),
    })()
    class Client:
        async def get(self, *_args, **_kwargs):
            return response

    client = Client()

    class AsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return client

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(pinterest_mod.httpx, "AsyncClient", AsyncClient)
    result = await PinterestCollector().probe_profile("alice")

    assert result.exists is True
    assert result.fields["following_count"] == 35
    assert result.fields["monthly_views"] == 1_200_000


@pytest.mark.asyncio
async def test_pinterest_profile_probe_parses_compact_serialized_counts(monkeypatch):
    response = type("Response", (), {
        "status_code": 200,
        "url": "https://www.pinterest.com/alice/",
        "text": (
            '{"full_name":"Alice","following_count":"1.4K",'
            '"monthly_views":"2.3B"}'
        ),
    })()
    class Client:
        async def get(self, *_args, **_kwargs):
            return response

    class AsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return Client()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(pinterest_mod.httpx, "AsyncClient", AsyncClient)
    result = await PinterestCollector().probe_profile("alice")

    assert result.fields["following_count"] == 1_400
    assert result.fields["monthly_views"] == 2_300_000_000


@pytest.mark.asyncio
async def test_pinterest_profile_probe_rejects_homepage_redirect(monkeypatch):
    response = type("Response", (), {
        "status_code": 200,
        "url": "https://www.pinterest.com/",
        "text": '{"full_name":"Pinterest Home","follower_count":999}',
    })()

    class Client:
        async def get(self, *_args, **_kwargs):
            return response

    class AsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return Client()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(pinterest_mod.httpx, "AsyncClient", AsyncClient)
    result = await PinterestCollector().probe_profile("alice")

    assert result.exists is False
    assert result.fields == {}
    assert result.error == "redirect:unexpected_target"


def test_pinterest_pin_ownership_requires_exact_visible_membership():
    _boards, pins = PinterestCollector._parse_native_page(
        "https://www.pinterest.com/alice/travel/",
        {
            "title": "Travel",
            "primary_heading": "Travel",
            "board_header_text": "Travel board 42 pins",
            "body_text": "Travel board 42 pins",
            "anchors": [
                {
                    "href": "https://www.pinterest.com/pin/12345/",
                    "membership_links": [
                        "https://www.pinterest.com/alice/travel/",
                    ],
                },
                {
                    "href": "https://www.pinterest.com/pin/67890/",
                    "membership_links": [
                        "https://www.pinterest.com/alice/recipes/",
                    ],
                },
                {
                    "href": "https://www.pinterest.com/pin/11111/",
                    "membership_links": [
                        "https://www.pinterest.com/other/travel/",
                    ],
                },
            ],
        },
    )

    by_id = {pin["id"]: pin for pin in pins}
    assert by_id["12345"]["owner_verified"] is True
    assert by_id["12345"]["username"] == "alice"
    assert by_id["12345"]["board_id"] == "alice/travel"
    assert by_id["67890"]["owner_verified"] is False
    assert by_id["67890"]["username"] is None
    assert by_id["11111"]["owner_verified"] is False


def test_pinterest_profile_pin_ownership_needs_verified_identity_and_matching_link():
    target = "https://www.pinterest.com/alice/"
    anchors = [
        {
            "href": "https://www.pinterest.com/pin/12345/",
            "membership_links": ["https://www.pinterest.com/alice/travel/"],
        },
        {
            "href": "https://www.pinterest.com/pin/67890/",
            "membership_links": ["https://www.pinterest.com/other/travel/"],
        },
    ]

    _boards, unverified_pins = PinterestCollector._parse_native_page(
        target, {"anchors": anchors, "profile_identity_verified": False},
    )
    _boards, verified_pins = PinterestCollector._parse_native_page(
        target, {"anchors": anchors, "profile_identity_verified": True},
    )

    assert all(pin["owner_verified"] is False for pin in unverified_pins)
    assert {pin["id"] for pin in verified_pins if pin["owner_verified"]} == {"12345"}


def test_pinterest_profile_page_identity_attributes_its_visible_pin_cards():
    target = "https://www.pinterest.com/alice/"
    _boards, pins = PinterestCollector._parse_native_page(
        target,
        {
            "url": target,
            "pin_cards": [{
                "href": "https://www.pinterest.com/pin/12345/",
                "pin_id": "12345",
                "membership_links": [],
            }],
        },
    )

    assert len(pins) == 1
    assert pins[0]["owner_verified"] is True
    assert pins[0]["username"] == "alice"


def test_pinterest_upsert_preserves_verified_board_link_without_new_board_context():
    expression = " ".join(_verified_board_link_conflict("board_id").split())

    assert "EXCLUDED.metadata->>'owner_verified'='true' AND EXCLUDED.board_id IS NOT NULL" in expression
    assert "THEN EXCLUDED.board_id" in expression
    assert "pinterest_pins.username IS NOT DISTINCT FROM EXCLUDED.username" in expression
    assert "THEN pinterest_pins.board_id" in expression
    assert "WHEN EXCLUDED.metadata->>'owner_verified'='true' THEN NULL" in expression
    assert expression.endswith("ELSE NULL END")

    with pytest.raises(ValueError, match="unsupported_board_link_column"):
        _verified_board_link_conflict("username")


def test_pinterest_target_validation_rejects_nonpublic_routes():
    assert _pinterest_page_kind("https://www.pinterest.com/alice/travel/") == ("board", "alice", "travel")
    assert _pinterest_page_kind("https://www.pinterest.com/pin/12345/") == ("pin", "12345", None)
    assert _pinterest_page_kind("https://www.pinterest.com/pin/not-a-number/") is None
    assert _pinterest_page_kind("https://www.pinterest.com/alice/_saved/") is None
    assert _pinterest_page_kind("http://www.pinterest.com/alice/") is None
    assert _pinterest_page_kind("https://evil.example/alice/") is None


def test_pinterest_profile_redirect_stays_with_same_owner():
    target = ("profile", "alice", None)

    assert _same_pinterest_page_kind(
        "https://www.pinterest.com/alice/_created/", target,
    )
    assert _same_pinterest_page_kind(
        "https://www.pinterest.com/alice/travel/", target,
    )
    assert _same_pinterest_page_kind(
        "https://www.pinterest.com/ALICE/Travel/", target,
    )
    assert _same_pinterest_page_kind(
        "https://www.pinterest.com/pin/12345/", ("pin", "12345", None),
    )
    assert not _same_pinterest_page_kind(
        "https://www.pinterest.com/pin/99999/", ("pin", "12345", None),
    )
    assert not _same_pinterest_page_kind(
        "https://www.pinterest.com/other/_created/", target,
    )


def test_pinterest_following_roster_only_accepts_same_site_accounts_and_skips_verified():
    links = [
        {"href": "https://www.pinterest.com/alice/", "is_following": True},
        {"href": "https://www.pinterest.com/owner/", "is_following": True},
        {"href": "https://www.pinterest.com/alice/", "is_following": True},
        {
            "href": "https://www.pinterest.com/official/",
            "is_following": True,
            "profile_is_verified": True,
        },
        {"href": "https://example.com/outside/", "is_following": True},
        {"href": "https://www.pinterest.com/alice/travel/", "is_following": True},
        {"href": "https://www.pinterest.com/unknown/", "is_following": True},
        {"href": "https://www.pinterest.com/suggested/", "is_following": False},
    ]

    assert pinterest_mod._pinterest_following_handles(
        "https://www.pinterest.com/owner/", "owner", links,
        following_view_confirmed=True,
    ) == ["alice", "unknown"]


def test_pinterest_following_roster_rejects_redirected_or_wrong_owner_page():
    links = [{"href": "https://www.pinterest.com/alice/", "is_following": True}]

    assert pinterest_mod._pinterest_following_handles(
        "https://www.pinterest.com/owner/", "owner", links,
    ) == []
    assert pinterest_mod._pinterest_following_handles(
        "https://www.pinterest.com/other/", "owner", links,
        following_view_confirmed=True,
    ) == []


@pytest.mark.asyncio
async def test_pinterest_following_refresh_replaces_only_a_complete_owner_snapshot(monkeypatch):
    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Connection:
        def __init__(self):
            self.statements = []

        def transaction(self):
            return Transaction()

        async def execute(self, sql, *args):
            self.statements.append(("execute", " ".join(sql.split()), args))

        async def executemany(self, sql, args):
            self.statements.append(("executemany", " ".join(sql.split()), args))

    class Acquire:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            return self.connection

        async def __aexit__(self, *_args):
            return False

    class Pool:
        def __init__(self, connection):
            self.connection = connection

        def acquire(self):
            return Acquire(self.connection)

    connection = Connection()
    collector = object.__new__(PinterestCollector)
    collector.pool = Pool(connection)
    roster_calls = 0

    async def read_roster(_storage_state):
        nonlocal roster_calls
        roster_calls += 1
        return "owner", ["alice"], 1, True

    monkeypatch.setattr(pinterest_mod, "_load_pinterest_storage_state", lambda: {"cookies": []})
    collector._read_own_following_roster = read_roster

    assert await collector._refresh_own_following_edges() == 1
    assert "DELETE FROM follow_edges" in connection.statements[0][1]
    assert connection.statements[1][0] == "executemany"
    assert connection.statements[1][2] == [("owner", "alice", "alice")]
    assert await collector._refresh_own_following_edges() == 0
    assert roster_calls == 1


@pytest.mark.asyncio
async def test_pinterest_following_refresh_does_not_delete_edges_for_partial_snapshot(monkeypatch):
    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Connection:
        def __init__(self):
            self.statements = []

        def transaction(self):
            return Transaction()

        async def execute(self, sql, *args):
            self.statements.append(("execute", " ".join(sql.split()), args))

        async def executemany(self, sql, args):
            self.statements.append(("executemany", " ".join(sql.split()), args))

    class Acquire:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            return self.connection

        async def __aexit__(self, *_args):
            return False

    class Pool:
        def __init__(self, connection):
            self.connection = connection

        def acquire(self):
            return Acquire(self.connection)

    connection = Connection()
    collector = object.__new__(PinterestCollector)
    collector.pool = Pool(connection)

    async def read_partial_roster(_storage_state):
        return "owner", ["alice"], 0, False

    monkeypatch.setattr(pinterest_mod, "_load_pinterest_storage_state", lambda: {"cookies": []})
    collector._read_own_following_roster = read_partial_roster

    assert await collector._refresh_own_following_edges() == 1
    assert not any("DELETE FROM follow_edges" in statement[1] for statement in connection.statements)
    assert connection.statements[0][0] == "executemany"


@pytest.mark.asyncio
async def test_pinterest_followed_handle_navigates_with_cookie_context(monkeypatch):
    import sys
    from types import ModuleType

    storage_state = {"cookies": [{"name": "session", "value": "test-cookie"}]}
    context_states = []
    read_calls = []

    class Context:
        async def close(self):
            return None

    class Browser:
        async def new_context(self, **kwargs):
            context_states.append(kwargs.get("storage_state"))
            return Context()

        async def close(self):
            return None

    class Chromium:
        async def launch(self, **_kwargs):
            return Browser()

    class Playwright:
        chromium = Chromium()

        async def stop(self):
            return None

    class PlaywrightManager:
        async def start(self):
            return Playwright()

    playwright_module = ModuleType("playwright")
    async_api_module = ModuleType("playwright.async_api")
    async_api_module.async_playwright = lambda: PlaywrightManager()
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.async_api", async_api_module)
    monkeypatch.setattr(pinterest_mod, "_load_pinterest_storage_state", lambda: storage_state)

    async def fetch(*_args, **_kwargs):
        raise AssertionError("authenticated followed targets must navigate in Playwright")

    monkeypatch.setattr(pinterest_mod, "_fetch_pinterest_html", fetch)
    collector = object.__new__(PinterestCollector)

    async def read(_context, url, _target_kind, html, **kwargs):
        read_calls.append((url, html, kwargs))
        return {
            "url": url,
            "profile_identity_verified": True,
            "profile_is_verified": False,
            "pin_cards": [{
                "href": "https://www.pinterest.com/pin/12345/",
                "pin_id": "12345",
                "membership_links": [],
            }],
        }

    monkeypatch.setattr(collector, "_read_public_page", read)
    _boards, pins = await collector._scrape_public_page(
        "https://www.pinterest.com/alice/",
        target_source="followed_handle_candidate",
    )

    assert context_states == [storage_state]
    assert read_calls[0][0] == "https://www.pinterest.com/alice/"
    assert read_calls[0][1] is None
    assert read_calls[0][2]["direct_navigation"] is True
    assert pins[0]["owner_verified"] is True


@pytest.mark.asyncio
async def test_pinterest_authenticated_navigation_keeps_redirects_within_same_owner():
    class Response:
        status = 200

    class Request:
        def __init__(self, page, url):
            self.frame = page.main_frame
            self.url = url

        @staticmethod
        def is_navigation_request():
            return True

    class Route:
        def __init__(self, request):
            self.request = request
            self.action = None

        async def continue_(self):
            self.action = "continue"

        async def abort(self):
            self.action = "abort"

        async def fulfill(self, **_kwargs):
            self.action = "fulfill"

    class Page:
        def __init__(self, urls):
            self.urls = urls
            self.main_frame = object()
            self.actions = []

        async def route(self, _pattern, handler):
            self.handler = handler

        async def goto(self, _url, **_kwargs):
            for url in self.urls:
                route = Route(Request(self, url))
                await self.handler(route)
                self.actions.append(route.action)
                if route.action == "abort":
                    raise RuntimeError("navigation aborted")
            return Response()

        async def wait_for_timeout(self, _milliseconds):
            return None

        async def evaluate(self, _script, _argument=None):
            if _argument is None:
                return None
            return {
                "url": self.urls[-1],
                "profile_identity_verified": True,
                "profile_is_verified": False,
                "body_text": "",
            }

    class Context:
        def __init__(self, page):
            self.page = page

        async def new_page(self):
            return self.page

    collector = object.__new__(PinterestCollector)
    target = "https://www.pinterest.com/alice/"
    same_owner_page = Page([
        target,
        "https://www.pinterest.com/alice/_created/",
    ])
    await collector._read_public_page(
        Context(same_owner_page), target, ("profile", "alice", None), None,
        direct_navigation=True,
    )
    assert same_owner_page.actions == ["continue", "continue"]

    cross_owner_page = Page([
        target,
        "https://www.pinterest.com/other/",
    ])
    with pytest.raises(RuntimeError, match="public_redirect_rejected"):
        await collector._read_public_page(
            Context(cross_owner_page), target, ("profile", "alice", None), None,
            direct_navigation=True,
        )
    assert cross_owner_page.actions == ["continue", "abort"]


def test_pinterest_retry_after_supports_delta_and_http_date():
    now = datetime(2026, 10, 14, 17, 0, tzinfo=timezone.utc)
    assert _pinterest_retry_after_seconds("75", now=now) == 75
    assert _pinterest_retry_after_seconds("Wed, 14 Oct 2026 17:02:00 GMT", now=now) == 120
    assert _pinterest_retry_after_seconds("invalid", now=now) is None


@pytest.mark.asyncio
async def test_pinterest_http_error_preserves_retry_after_without_response_body(monkeypatch):
    class Response:
        status_code = 429
        headers = {"Retry-After": "900"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(pinterest_mod.httpx, "AsyncClient", Client)

    with pytest.raises(_PinterestPublicHttpError) as exc_info:
        await _fetch_pinterest_html(
            "https://www.pinterest.com/alice/",
            ("profile", "alice", None),
            storage_state=None,
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after_seconds == 900


def test_pinterest_authenticated_content_is_limited_to_anonymous_public_ids():
    public_boards = [{"id": "alice/travel", "name": "Travel", "pin_count": 42}]
    public_pins = [{"id": "123"}]
    authenticated_boards = [
        {"id": "alice/travel", "name": "Authenticated title", "pin_count": 99},
        {"id": "alice/secret", "name": "Secret", "pin_count": 1},
    ]
    authenticated_pins = [{"id": "123"}, {"id": "999"}]

    boards, pins = PinterestCollector._intersect_public_content(
        public_boards, public_pins, authenticated_boards, authenticated_pins,
    )

    assert boards == public_boards
    assert pins == public_pins


@pytest.mark.asyncio
async def test_pinterest_public_board_keeps_authenticated_pin_cards(monkeypatch):
    """A verified public board can hide cards until the cookie session loads."""
    import sys
    from types import ModuleType

    class Context:
        async def close(self):
            return None

    class Browser:
        async def new_context(self, **_kwargs):
            return Context()

        async def close(self):
            return None

    class Chromium:
        async def launch(self, **_kwargs):
            return Browser()

    class Playwright:
        chromium = Chromium()

        async def stop(self):
            return None

    class PlaywrightManager:
        async def start(self):
            return Playwright()

    playwright_module = ModuleType("playwright")
    async_api_module = ModuleType("playwright.async_api")
    async_api_module.async_playwright = lambda: PlaywrightManager()
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.async_api", async_api_module)
    monkeypatch.setattr(pinterest_mod, "_load_pinterest_storage_state", lambda: {"cookies": []})

    async def fetch(*_args, **_kwargs):
        return "https://www.pinterest.com/alice/travel/", "<html></html>"

    monkeypatch.setattr(pinterest_mod, "_fetch_pinterest_html", fetch)
    collector = object.__new__(PinterestCollector)
    reads = iter((
        {
            "url": "https://www.pinterest.com/alice/travel/",
            "title": "Travel", "primary_heading": "Travel", "board_header_text": "42 Pins",
            "pin_cards": [],
        },
        {
            "url": "https://www.pinterest.com/alice/travel/",
            "title": "Travel", "primary_heading": "Travel", "board_header_text": "42 Pins",
            "pin_cards": [{
                "href": "https://www.pinterest.com/pin/123/", "pin_id": "123",
                "membership_links": ["https://www.pinterest.com/alice/travel/"],
                "image_url": "https://i.pinimg.com/originals/image.jpg",
            }],
        },
    ))

    async def read(*_args, **_kwargs):
        return next(reads)

    monkeypatch.setattr(collector, "_read_public_page", read)
    boards, pins = await collector._scrape_public_page("https://www.pinterest.com/alice/travel/")

    assert len(boards) == 1
    assert [pin["id"] for pin in pins] == ["123"]


def test_pinterest_board_is_not_public_without_its_anonymous_heading_and_count():
    boards, pins = PinterestCollector._parse_native_page(
        "https://www.pinterest.com/alice/travel/",
        {
            "title": "Travel",
            "body_text": "Some unrelated panel 12 pins",
            "anchors": [{"href": "https://www.pinterest.com/pin/123/"}],
        },
    )

    assert pins
    assert not PinterestCollector._has_public_content(
        ("board", "alice", "travel"), boards, pins,
    )


def test_pinterest_private_markers_are_detected_in_page_and_serialized_state():
    assert _contains_private_marker({"body_text": "This is a secret board"})
    assert _contains_private_marker({"serialized_state": '{"is_secret": true}'})
    assert not _contains_private_marker({"body_text": "Public travel board"})


@pytest.mark.asyncio
async def test_pinterest_rejects_offsite_redirect_before_following_it(monkeypatch):
    class Response:
        status_code = 302
        headers = {"location": "https://evil.example/alice/"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            self.calls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, **_kwargs):
            self.calls.append((method, url))
            return Response()

    client = Client(follow_redirects=False)
    monkeypatch.setattr(pinterest_mod.httpx, "AsyncClient", lambda **_kwargs: client)

    with pytest.raises(RuntimeError, match="public_redirect_rejected"):
        await _fetch_pinterest_html(
            "https://www.pinterest.com/alice/",
            ("profile", "alice", None),
            storage_state=None,
        )

    assert len(client.calls) == 1


def test_snapchat_allowlist_limits_requests_to_public_pages():
    assert _allowed_public_page("https://www.snapchat.com/discover")
    assert _allowed_public_page("https://www.snapchat.com/spotlight")
    assert _allowed_public_page("https://www.snapchat.com/@alice")
    assert _allowed_public_page("https://www.snapchat.com/add/alice")
    assert _allowed_public_page("https://story.snapchat.com/@alice")
    assert _allowed_public_page(httpx.URL("https://www.snapchat.com/discover"))
    assert not _allowed_public_page("https://www.snapchat.com/chat/alice")
    assert not _allowed_public_page("http://www.snapchat.com/discover")
    assert not _allowed_public_page("https://evil.example/discover")


def test_snapchat_add_profile_url_only_accepts_safe_handles():
    assert _snapchat_add_profile_url("alice") == "https://www.snapchat.com/add/alice"
    assert _snapchat_add_profile_url("@alice.name") == "https://www.snapchat.com/add/alice.name"
    assert _snapchat_add_profile_url("../outside") is None
    assert _snapchat_add_profile_url(None) is None


def test_snapchat_native_seeds_global_public_discover_and_spotlight_pages():
    queries = "\n".join(_SEED_QUERIES["snapchat"])

    assert "https://www.snapchat.com/discover" in queries
    assert "https://www.snapchat.com/spotlight" in queries
    assert "'snapchat_discover', 15" in queries
    assert "'snapchat_spotlight', 15" in queries


def test_snapchat_retry_after_supports_delta_and_http_date():
    now = datetime(2026, 10, 14, 17, 0, tzinfo=timezone.utc)
    assert _retry_after_seconds("75", now=now) == 75
    assert _retry_after_seconds("Wed, 14 Oct 2026 17:02:00 GMT", now=now) == 120
    assert _retry_after_seconds("invalid", now=now) is None
    assert _retry_after_seconds("inf", now=now) is None


@pytest.mark.asyncio
async def test_snapchat_queue_retarget_preserves_existing_schedule():
    class Conn:
        query = ""

        async def execute(self, query, *_args):
            self.query = query

    conn = Conn()
    await retarget_snapchat_profile_targets(conn)

    assert "https://story.snapchat.com/@" in conn.query
    assert "q.status <> 'claimed' OR q.claim_expires_at <= now()" in conn.query
    assert "q.claim_expires_at <= now()) THEN 0" in conn.query
    assert "next_visit_at" not in conn.query


def test_snapchat_public_http_error_keeps_only_status_and_retry_hint():
    error = _PublicPageHttpError(429, 900)
    assert str(error) == "public_http_429"
    assert error.status_code == 429
    assert error.retry_after_seconds == 900


def test_snapchat_rejects_unsafe_redirect_before_second_request(monkeypatch):
    class Response:
        status_code = 302
        headers = {"Location": "https://evil.example/collect"}
        url = "https://www.snapchat.com/discover"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    class Session:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def stream(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return Response()

    session = Session()
    monkeypatch.setattr(snapchat_mod.httpx, "Client", lambda **_kwargs: session)

    try:
        snapchat_mod.SnapchatCollector._fetch_public_page("https://www.snapchat.com/discover")
    except RuntimeError as exc:
        assert str(exc) == "public_redirect_rejected"
    else:
        raise AssertionError("unsafe redirect was followed")

    assert session.calls == [
        ("GET", "https://www.snapchat.com/discover", {
            "headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
        }),
    ]


def test_snapchat_timeout_has_a_distinct_queue_error(monkeypatch):
    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(snapchat_mod.httpx, "Client", lambda **_kwargs: Session())

    with pytest.raises(RuntimeError, match="public_request_timeout") as error:
        snapchat_mod.SnapchatCollector._fetch_public_page(
            "https://www.snapchat.com/discover",
        )

    assert isinstance(error.value.__cause__, httpx.TimeoutException)


def test_snapchat_public_parser_reads_highlight_and_resolves_public_profile():
    html = '''<script id="__NEXT_DATA__" type="application/json">{
      "props":{"pageProps":{"initialApollo":{"state":{
        "story-1":{"__typename":"SnapProStory","storyId":"story-1","type":"highlight",
          "creator":{"__ref":"User:1"},"snaps":[{"__ref":"Snap:1"}]},
        "User:1":{"__typename":"PublicProfile","username":"alice"},
        "Snap:1":{"__typename":"Snap","contentUrl":"https://cf-st.sc-cdn.net/story.mp4"}
      }}}}}
    </script>'''

    items = _extract_public_snap_items(html, "https://www.snapchat.com/@alice", "alice")

    assert len(items) == 1
    assert items[0]["username"] == "alice"
    assert items[0]["media_url"] == "https://cf-st.sc-cdn.net/story.mp4"
    assert items[0]["metadata"]["content_type"] == "highlight"


def test_snapchat_story_page_parser_emits_each_public_content_type():
    html = '''<script id="__NEXT_DATA__" type="application/json">{
      "props":{"pageProps":{
        "userProfile":{"publicProfileInfo":{"username":"alice"}},
        "story":{"storyId":{"value":"active-story"},"snapList":[
          {"snapId":{"value":"story-snap"},"timestampInSec":{"value":1791997200},
           "snapMediaType":{"value":1},"snapUrls":{"mediaUrl":"https://cf-st.sc-cdn.net/story.mp4"}}
        ]},
        "curatedHighlights":[{"highlightId":{"value":"highlight-1"},
          "storyTitle":{"value":"Trip"},"snapList":[
            {"snapId":{"value":"highlight-snap"},"timestampInSec":{"value":1791997200},
             "snapUrls":{"mediaUrl":"https://cf-st.sc-cdn.net/highlight.mp4"}}
          ]}],
        "spotlightHighlights":[{"spotlightId":{"value":"spotlight-1"},
          "snapList":[{"snapId":{"value":"spotlight-snap"},
            "snapUrls":{"mediaUrl":"https://cf-st.sc-cdn.net/spotlight.mp4"}}]}
        ]
      }}
    }</script>'''

    items = _extract_public_snap_items(
        html, "https://story.snapchat.com/@alice", "alice",
    )

    assert len(items) == 3
    assert {item["metadata"]["content_type"] for item in items} == {
        "public_story", "highlight", "spotlight",
    }
    assert {item["username"] for item in items} == {"alice"}
    assert {item["media_url"] for item in items} == {
        "https://cf-st.sc-cdn.net/story.mp4",
        "https://cf-st.sc-cdn.net/highlight.mp4",
        "https://cf-st.sc-cdn.net/spotlight.mp4",
    }


@pytest.mark.parametrize(
    "user_profile_json",
    [
        # Flat legacy shape with the current `badge` verified marker.
        '{"publicProfileInfo":{"username":"alice","badge":1}}',
        # Discriminated-union shape Snapchat shipped later: the verified marker
        # lives on the object named by `$case`. Before the shape fix the parser
        # read an empty dict here and the exclusion silently went dead.
        '{"$case":"publicProfileInfo","publicProfileInfo":{"username":"alice","badge":1}}',
        # `official` bool as an alternative marker.
        '{"publicProfileInfo":{"username":"alice","official":true}}',
    ],
)
def test_snapchat_parser_excludes_verified_public_profiles(user_profile_json):
    html = (
        '<script id="__NEXT_DATA__" type="application/json">{'
        '"props":{"pageProps":{'
        f'"userProfile":{user_profile_json},'
        '"story":{"storyId":{"value":"s"},"snapList":[{"snapId":{"value":"snap"},'
        '"snapUrls":{"mediaUrl":"https://cf-st.sc-cdn.net/story.mp4"}}]}'
        '}}}</script>'
    )
    items = _extract_public_snap_items(html, "https://story.snapchat.com/@alice", "alice")
    assert items == []


@pytest.mark.asyncio
async def test_snapchat_native_scrape_falls_back_to_public_add_page_on_story_404(monkeypatch):
    profile_html = '''<script id="__NEXT_DATA__" type="application/json">{
      "props":{"pageProps":{"userProfile":{"publicProfileInfo":{"username":"alice"}},
        "curatedHighlights":[{"highlightId":"highlight-1","storyTitle":"Trip",
          "snapList":[{"snapId":"highlight-snap",
            "snapUrls":{"mediaUrl":"https://cf-st.sc-cdn.net/highlight.mp4"}}]}]}}
    }</script>'''
    calls = []

    def fetch(url):
        calls.append(url)
        if url == "https://story.snapchat.com/@alice":
            raise _PublicPageHttpError(404)
        return profile_html

    monkeypatch.setattr(
        snapchat_mod.SnapchatCollector,
        "_fetch_public_page",
        staticmethod(fetch),
    )
    collector = object.__new__(snapchat_mod.SnapchatCollector)

    final_url, items = await collector._scrape_public_items(
        "https://story.snapchat.com/@alice", "alice",
    )

    assert calls == [
        "https://story.snapchat.com/@alice",
        "https://www.snapchat.com/add/alice",
    ]
    assert final_url == "https://www.snapchat.com/add/alice"
    assert len(items) == 1
    assert items[0]["metadata"]["content_type"] == "highlight"


@pytest.mark.asyncio
async def test_snapchat_native_scrape_completes_empty_public_profiles(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        return '<html><div id="root"></div></html>'

    monkeypatch.setattr(
        snapchat_mod.SnapchatCollector,
        "_fetch_public_page",
        staticmethod(fetch),
    )
    collector = object.__new__(snapchat_mod.SnapchatCollector)

    final_url, items = await collector._scrape_public_items(
        "https://story.snapchat.com/@alice", "alice",
    )

    assert calls == [
        "https://story.snapchat.com/@alice",
        "https://www.snapchat.com/add/alice",
    ]
    assert final_url == "https://www.snapchat.com/add/alice"
    assert items == []


@pytest.mark.asyncio
async def test_snapchat_native_scrape_does_not_fallback_after_rate_limit(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        raise _PublicPageHttpError(429, 900)

    monkeypatch.setattr(
        snapchat_mod.SnapchatCollector,
        "_fetch_public_page",
        staticmethod(fetch),
    )
    collector = object.__new__(snapchat_mod.SnapchatCollector)

    with pytest.raises(_PublicPageHttpError) as error:
        await collector._scrape_public_items(
            "https://story.snapchat.com/@alice", "alice",
        )

    assert error.value.retry_after_seconds == 900
    assert calls == ["https://story.snapchat.com/@alice"]


@pytest.mark.asyncio
async def test_snapchat_native_scrape_stops_on_explicit_verified_badge(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        return '<div aria-label="Verified account"></div>'

    monkeypatch.setattr(
        snapchat_mod.SnapchatCollector,
        "_fetch_public_page",
        staticmethod(fetch),
    )
    collector = object.__new__(snapchat_mod.SnapchatCollector)

    with pytest.raises(RuntimeError, match="verified_account_excluded"):
        await collector._scrape_public_items(
            "https://story.snapchat.com/@alice", "alice",
        )

    assert calls == ["https://story.snapchat.com/@alice"]


def test_snapchat_item_cap_gives_each_content_type_a_bounded_share():
    story_snaps = [
        {
            "snapId": {"value": f"story-{index}"},
            "snapUrls": {"mediaUrl": f"https://cf-st.sc-cdn.net/story-{index}.mp4"},
        }
        for index in range(25)
    ]
    payload = {"props": {"pageProps": {
        "story": {"snapList": story_snaps},
        "curatedHighlights": [{
            "highlightId": {"value": "highlight-1"},
            "snapList": [{
                "snapId": {"value": "highlight-snap"},
                "snapUrls": {"mediaUrl": "https://cf-st.sc-cdn.net/highlight.mp4"},
            }],
        }],
        "spotlightHighlights": [{
            "spotlightId": {"value": "spotlight-1"},
            "snapList": [{
                "snapId": {"value": "spotlight-snap"},
                "snapUrls": {"mediaUrl": "https://cf-st.sc-cdn.net/spotlight.mp4"},
            }],
        }],
    }}}
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script>"
    )

    items = _extract_public_snap_items(
        html, "https://story.snapchat.com/@alice", "alice",
    )

    types = [item["metadata"]["content_type"] for item in items]
    assert len(items) == 25
    assert types.count("public_story") == 23
    assert types.count("highlight") == 1
    assert types.count("spotlight") == 1


@pytest.mark.parametrize("payload", ["[]", "null", "{\"props\":null}"])
def test_snapchat_story_page_parser_ignores_unexpected_next_data_shapes(payload):
    html = f'<script id="__NEXT_DATA__" type="application/json">{payload}</script>'

    assert _extract_public_snap_items(
        html, "https://story.snapchat.com/@alice", "alice",
    ) == []


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("public_story", ("snapchat_stories", "story_id")),
        ("spotlight", ("snapchat_spotlights", "spotlight_id")),
        ("highlight", ("snapchat_highlights", "highlight_id")),
    ],
)
def test_snapchat_public_content_uses_its_own_table(content_type, expected):
    assert snapchat_mod._snapchat_storage_target(content_type) == expected


def test_snapchat_storage_rejects_unrecognized_content_types():
    with pytest.raises(ValueError, match="unsupported_snapchat_content_type"):
        snapchat_mod._snapchat_storage_target("private_story")


def test_pinterest_media_candidates_upgrade_sized_pinimg_urls_and_reject_offsite():
    assert pinterest_mod._pinterest_media_candidates(
        "https://i.pinimg.com/236x/26/b5/e6/26b5e64d.jpg"
    ) == [
        "https://i.pinimg.com/originals/26/b5/e6/26b5e64d.jpg",
        "https://i.pinimg.com/236x/26/b5/e6/26b5e64d.jpg",
    ]
    assert pinterest_mod._pinterest_media_candidates(
        "https://i.pinimg.com/originals/26/b5/e6/26b5e64d.jpg"
    ) == ["https://i.pinimg.com/originals/26/b5/e6/26b5e64d.jpg"]
    assert pinterest_mod._pinterest_media_candidates("https://evil.example/a.jpg") == []
    assert pinterest_mod._pinterest_media_candidates("http://i.pinimg.com/236x/a.jpg") == []


def test_pinterest_inspect_media_validates_magic_and_size():
    jpeg = b"\xff\xd8\xff\xe0" + b"a" * 2000
    png = b"\x89PNG\r\n\x1a\n" + b"b" * 2000
    mp4 = b"\x00\x00\x00\x20ftypisom" + b"c" * 2000
    assert pinterest_mod._inspect_pinterest_media(jpeg) == ("photo", "jpg")
    assert pinterest_mod._inspect_pinterest_media(png) == ("photo", "png")
    assert pinterest_mod._inspect_pinterest_media(mp4) == ("video", "mp4")
    assert pinterest_mod._inspect_pinterest_media(b"<html>not image</html>" * 100) is None
    assert pinterest_mod._inspect_pinterest_media(b"\xff\xd8\xff" + b"a" * 10) is None


@pytest.mark.asyncio
async def test_pinterest_download_pending_pin_media_falls_back_from_originals_and_writes_vault(monkeypatch, tmp_path):
    class FakeConn:
        def __init__(self, rows):
            self.rows = rows
            self.executes = []

        async def fetch(self, *_args, **_kwargs):
            return self.rows

        async def execute(self, query, *args):
            self.executes.append((query, args))
            return "UPDATE 1"

    class Acquire:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, *_args):
            return None

    class FakePool:
        def __init__(self, conn):
            self.conn = conn

        def acquire(self):
            return Acquire(self.conn)

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"x" * 2048

    class FakeResp:
        def __init__(self, status_code, content=b""):
            self.status_code = status_code
            self.content = content
            self.headers = {}

    class FakeClient:
        def __init__(self, **_kwargs):
            self.calls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, **_kwargs):
            self.calls.append(url)
            if "/originals/" in url:
                return FakeResp(403)
            return FakeResp(200, jpeg_bytes)

    client = FakeClient()
    monkeypatch.setattr(pinterest_mod.httpx, "AsyncClient", lambda **_kwargs: client)
    monkeypatch.setattr(pinterest_mod, "VAULT_ROOT", tmp_path)

    conn = FakeConn([
        {
            "pin_id": "123456789",
            "username": "alice",
            "image_url": "https://i.pinimg.com/236x/aa/bb/cc/hash.jpg",
            "pin_url": "https://www.pinterest.com/pin/123456789/",
            "title": "Decor",
            "board_id": "alice/decor",
            "metadata": {"owner_verified": True},
        }
    ])
    collector = object.__new__(PinterestCollector)
    collector.SOURCE_NAME = "pinterest"
    collector.pool = FakePool(conn)
    collector._progress_count = 0
    collector._upstream_check_succeeded = False
    collector.build_filename = lambda eid, ename, ct, cid, extension="jpg": f"{cid}.{extension}"
    inserted_calls = []

    async def fake_insert_media_item(**kwargs):
        inserted_calls.append(kwargs)
        return True

    collector.insert_media_item = fake_insert_media_item
    monkeypatch.setattr(
        pinterest_mod,
        "write_atomic_artifact",
        lambda **kwargs: type("Artifact", (), {
            "ok": True,
            "partial": False,
            "path": tmp_path / "123456789.jpg",
            "relative_path": "pinterest/123456789.jpg",
            "blob_relative_path": "blobs/123456789.jpg",
            "file_size": len(kwargs["data"]),
            "sha256": "abc123",
            "sidecar": None,
            "duplicate_blob": False,
            "error": None,
        })(),
    )

    stored = await collector._download_pending_pin_media()

    assert stored == 1
    assert client.calls == [
        "https://i.pinimg.com/originals/aa/bb/cc/hash.jpg",
        "https://i.pinimg.com/236x/aa/bb/cc/hash.jpg",
    ]
    assert len(inserted_calls) == 1
    assert inserted_calls[0]["content_id"] == "123456789"
    assert inserted_calls[0]["entity_name"] == "alice"
    assert inserted_calls[0]["source_url"] == "https://www.pinterest.com/pin/123456789/"
    assert json.loads(conn.executes[-1][1][1])["media_download_status"] == "done"


def test_snapchat_jsonld_profile_page_yields_highlights_and_spotlights():
    """Snapchat's App-Router profile pages (2026-12) dropped __NEXT_DATA__ and
    expose public Highlights/Spotlights only as schema.org VideoObject JSON-LD.
    The extractor returned [] for every profile, silencing both tables."""
    from src.collectors.snapchat import _extract_public_snap_items

    def video(path, name, upload):
        return {
            "@type": "VideoObject",
            "url": f"https://www.snapchat.com/@creator{path}",
            "name": name,
            "thumbnailUrl": "https://cf-st.sc-cdn.net/d/thumb.410",
            "contentUrl": "https://cf-st.sc-cdn.net/d/media.1322",
            "uploadDate": upload,
            "encodingFormat": "video/mp4",
        }

    spotlight = {"@context": "https://schema.org", **video("/spotlight/W7_abc", "Clip", "2026-03-27T15:47:39.142Z")}
    # Live: some Spotlights carry only thumbnail + embedUrl, no contentUrl.
    del spotlight["contentUrl"]
    spotlight["embedUrl"] = "https://www.snapchat.com/spotlight/W7_abc"
    highlights = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "itemListElement": [
            video("/highlight/5784a883-8216-49fc-84bd-028c64de5057", "Hl", "2026-10-15T00:21:05.420Z"),
            # Foreign creator in the same list must be ignored.
            {**video("/highlight/x", "Other", "2026-10-15T00:00:00Z"),
             "url": "https://www.snapchat.com/@someoneelse/highlight/x"},
        ],
    }
    profile = {"@context": "https://schema.org", "@type": "ProfilePage", "mainEntity": {"@type": "Person"}}
    html = "<html><body>" + "".join(
        f'<script type="application/ld+json">{json.dumps(b)}</script>'
        for b in (profile, spotlight, highlights)
    ) + "</body></html>"

    items = _extract_public_snap_items(html, "https://www.snapchat.com/add/creator", "creator")
    by_type = {i["metadata"]["content_type"]: i for i in items}
    assert set(by_type) == {"spotlight", "highlight"}
    assert len(items) == 2
    hl = by_type["highlight"]
    assert hl["username"] == "creator"
    assert hl["media_url"] == "https://cf-st.sc-cdn.net/d/media.1322"
    assert hl["posted_at"].startswith("2026-10-15T00:21:05")
    assert hl["metadata"]["provider_id"] == "5784a883-8216-49fc-84bd-028c64de5057"
    sp = by_type["spotlight"]
    assert sp["media_url"] is None
    assert sp["thumbnail_url"] == "https://cf-st.sc-cdn.net/d/thumb.410"
    assert sp["metadata"]["embed_url"] == "https://www.snapchat.com/spotlight/W7_abc"
    # Stable ids: re-extracting the same page upserts, never duplicates.
    again = _extract_public_snap_items(html, "https://www.snapchat.com/add/creator", "creator")
    assert {i["id"] for i in again} == {i["id"] for i in items}


def test_snapchat_rsc_profile_tiles_yield_highlights_missing_from_jsonld():
    """App-Router profiles list only *video* Highlights in JSON-LD (and only a
    subset). Image-only Highlights and the rest of the shelf exist solely in
    the RSC ``self.__next_f.push`` stream as {"tile","playback"} objects, so
    eligible creators' Highlights were silently dropped."""
    from src.collectors.snapchat import _extract_public_snap_items

    cdn = "https://cf-st.sc-cdn.net/d/"
    image_highlight = {
        "playback": {
            "kind": "story",
            "sequence": {"items": [
                {"kind": "image", "id": "s1", "src": cdn + "a.400", "dwellMs": 7000},
                {"kind": "image", "id": "s2", "src": cdn + "b.400", "dwellMs": 7000},
            ]},
            "title": "Trip", "dateMs": 1787516950859,
        },
        "tile": {
            "id": "t1", "title": "Trip", "creatorName": "creator",
            "thumbnailUrl": cdn + "a.410", "href": "/@creator/highlight/HL_img1",
            "contentType": "story",
        },
        "postedAtMs": 1787516950859,
    }
    video_highlight = {
        "playback": {"kind": "story", "sequence": {"items": [
            {"kind": "video", "id": "v1", "src": cdn + "rsc-video.1322", "posterSrc": cdn + "p.410"},
        ]}},
        "tile": {"id": "t2", "title": "Vid", "thumbnailUrl": cdn + "p.410",
                 "href": "/@creator/highlight/5784a883-8216-49fc-84bd-028c64de5057"},
        "postedAtMs": 1787516000000,
    }
    spotlight = {
        "tile": {"id": "t3", "title": "Clip", "thumbnailUrl": cdn + "sp.410",
                 "href": "/@creator/spotlight/W7_abc"},
        "postedAtMs": 1771134617039,
        "playback": {"kind": "spotlight", "video": {
            "posterUrl": cdn + "sp.256", "videoUrl": cdn + "sp.27",
            "uploadTimestampMs": "1771134617039",
        }},
    }
    foreign = {**image_highlight, "tile": {**image_highlight["tile"], "href": "/@other/highlight/zz"}}
    panel = [None, ["$", "$L24", None, {"content": {"all": {"itemCount": 4, "panel": [
        "$", "$L25", None, {"tabId": "all", "items": [image_highlight, video_highlight, spotlight, foreign]},
    ]}}}]]
    rsc_line = "22:" + json.dumps(panel, separators=(",", ":")) + "\n"
    # Real pages split the RSC stream across several escaped push() chunks.
    cut = len(rsc_line) // 2
    pushes = "".join(
        f'<script>self.__next_f.push([1,{json.dumps(chunk)}])</script>'
        for chunk in (rsc_line[:cut], rsc_line[cut:])
    )
    # JSON-LD lists only the video Highlight, with its canonical contentUrl.
    ld = {"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [{
        "@type": "VideoObject",
        "url": "https://www.snapchat.com/@creator/highlight/5784a883-8216-49fc-84bd-028c64de5057",
        "name": "Vid", "thumbnailUrl": cdn + "p.410", "contentUrl": cdn + "ld-video.1322",
        "uploadDate": "2026-08-23T00:00:00Z",
    }]}
    html = (
        "<html><body>"
        f'<script type="application/ld+json">{json.dumps(ld)}</script>'
        f"{pushes}</body></html>"
    )

    items = _extract_public_snap_items(html, "https://www.snapchat.com/@creator", "creator")
    by_provider = {i["metadata"]["provider_id"]: i for i in items}
    assert set(by_provider) == {"HL_img1", "5784a883-8216-49fc-84bd-028c64de5057", "W7_abc"}

    img = by_provider["HL_img1"]
    assert img["metadata"]["content_type"] == "highlight"
    assert img["username"] == "creator"
    assert img["title"] == "Trip"
    assert img["media_url"] == cdn + "a.400"
    assert img["thumbnail_url"] == cdn + "a.410"
    assert img["posted_at"].startswith("2026-08-23")
    assert img["metadata"]["snap_count"] == 2
    assert img["metadata"]["source_format"] == "rsc"

    # Same highlight from both sources merges into one row; JSON-LD wins.
    vid = by_provider["5784a883-8216-49fc-84bd-028c64de5057"]
    assert vid["media_url"] == cdn + "ld-video.1322"
    assert vid["metadata"]["source_format"] == "json_ld"
    assert vid["metadata"]["snap_count"] == 1

    sp = by_provider["W7_abc"]
    assert sp["metadata"]["content_type"] == "spotlight"
    assert sp["media_url"] == cdn + "sp.27"


def test_snapchat_app_router_cap_is_per_content_type():
    """A long Spotlight shelf must not starve Highlights out of the bounded batch."""
    from src.collectors.snapchat import _extract_public_snap_items

    cdn = "https://cf-st.sc-cdn.net/d/"
    tiles = [
        {"tile": {"href": f"/@creator/spotlight/sp{n}", "thumbnailUrl": cdn + f"s{n}"},
         "playback": {"kind": "spotlight", "video": {"videoUrl": cdn + f"v{n}"}}}
        for n in range(30)
    ] + [
        {"tile": {"href": f"/@creator/highlight/hl{n}", "thumbnailUrl": cdn + f"h{n}"},
         "playback": {"kind": "story", "sequence": {"items": [{"kind": "image", "src": cdn + f"i{n}"}]}}}
        for n in range(3)
    ]
    line = "9:" + json.dumps(tiles, separators=(",", ":")) + "\n"
    html = f"<script>self.__next_f.push([1,{json.dumps(line)}])</script>"

    items = _extract_public_snap_items(html, "https://www.snapchat.com/@creator", "creator")
    kinds = [i["metadata"]["content_type"] for i in items]
    assert kinds.count("highlight") == 3
    assert kinds.count("spotlight") == 25


def test_snapchat_media_helpers_sniff_allowlist_and_doubled_urls():
    """media_items had 0 snapchat rows ever; the new archiver only fetches
    Snapchat CDN hosts, keeps real image/video bytes, and Discover's doubled
    "https://app.snapchat.comhttps://cf-st..." URLs are unwrapped."""
    from src.collectors.snapchat import _public_media_url, _snap_media_url_allowed, _sniff_snap_media

    assert _public_media_url("https://app.snapchat.comhttps://cf-st.sc-cdn.net/d/x.27") == "https://cf-st.sc-cdn.net/d/x.27"
    assert _snap_media_url_allowed("https://cf-st.sc-cdn.net/d/x")
    assert _snap_media_url_allowed("https://bolt-gcdn.sc-cdn.net/x")
    assert not _snap_media_url_allowed("https://evil.example/x.sc-cdn.net")
    assert not _snap_media_url_allowed("http://cf-st.sc-cdn.net/d/x")
    assert _sniff_snap_media(b"\x00\x00\x00 ftypisom" + b"\x00" * 8) == ("video", "mp4")
    assert _sniff_snap_media(b"\xff\xd8\xff\xe0" + b"\x00" * 12) == ("photo", "jpg")
    assert _sniff_snap_media(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ("photo", "webp")
    assert _sniff_snap_media(b"<html>nope</html>") is None
