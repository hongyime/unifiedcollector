"""instagram_comments must link to their post across both post-key shapes.

Post-page comments (harvested during media revisits since 2026-12-05) arrive
keyed "<media_pk>_<owner_pk>", while newer instagram_posts rows are keyed by a
bare "<media_pk>"; and some revisited posts have no row yet. Unlinked comments
lose all post context, so the bridge resolves either shape and otherwise
creates a never-clobbering stub post.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

from src.bridges.browser_ingest import _posts


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def _acq(self):
        yield self.conn

    def acquire(self):
        return self._acq()


_COMMENT = {"platform_comment_id": "180001", "author_username": "pal", "text": "hi", "created_at": 1796000000}


def _conn(fetchval_results):
    conn = MagicMock()
    conn.fetchval = AsyncMock(side_effect=list(fetchval_results))
    conn.execute = AsyncMock()
    return conn


def test_existing_bare_pk_post_links_without_stub():
    conn = _conn(["post-uuid"])
    n = asyncio.run(_posts._save_comments(_Pool(conn), "instagram", "3890227435745144360_75047125914", [_COMMENT]))
    assert n == 1
    lookup_sql, *lookup_args = conn.fetchval.await_args_list[0].args
    assert lookup_args == ["3890227435745144360_75047125914", "3890227435745144360"]
    assert "platform_post_id = $2" in lookup_sql
    sqls = [c.args[0] for c in conn.execute.await_args_list]
    assert not any("INSERT INTO instagram_posts" in s for s in sqls)
    comment_call = next(c for c in conn.execute.await_args_list if "INSERT INTO instagram_comments" in c.args[0])
    assert comment_call.args[2] == "post-uuid"
    assert "COALESCE(instagram_comments.post_id, EXCLUDED.post_id)" in comment_call.args[0]


def test_missing_post_gets_non_clobbering_stub(monkeypatch):
    monkeypatch.setattr(_posts, "_ensure_ig_profile", AsyncMock(return_value="profile-uuid"))
    conn = _conn([None, "stub-uuid"])
    n = asyncio.run(_posts._save_comments(_Pool(conn), "instagram", "3890227435745144360_75047125914", [_COMMENT]))
    assert n == 1
    stub = next(c for c in conn.execute.await_args_list if "INSERT INTO instagram_posts" in c.args[0])
    assert "ON CONFLICT (platform_post_id) DO NOTHING" in stub.args[0]
    assert stub.args[1:3] == ("3890227435745144360_75047125914", "profile-uuid")
    comment_call = next(c for c in conn.execute.await_args_list if "INSERT INTO instagram_comments" in c.args[0])
    assert comment_call.args[2] == "stub-uuid"


def test_bare_pk_without_owner_never_stubs():
    conn = _conn([None])
    asyncio.run(_posts._save_comments(_Pool(conn), "instagram", "3890227435745144360", [_COMMENT]))
    assert not any("INSERT INTO instagram_posts" in c.args[0] for c in conn.execute.await_args_list)


def test_tiktok_reply_parent_survives_upsert_conflict():
    conn = _conn([])
    reply = {
        "platform_comment_id": "reply-1",
        "author_username": "pal",
        "text": "reply",
        "parent_comment_id": "parent-1",
        "reply_count": 0,
        "created_at": 1796000000,
    }
    n = asyncio.run(_posts._save_comments(_Pool(conn), "tiktok", "7716240851936038164", [reply]))
    assert n == 1
    comment_call = next(c for c in conn.execute.await_args_list if "INSERT INTO tiktok_comments" in c.args[0])
    assert "parent_comment_id = COALESCE(EXCLUDED.parent_comment_id, tiktok_comments.parent_comment_id)" in comment_call.args[0]


def test_instagram_tagged_in_insert_is_idempotent_and_keeps_collected_at():
    conn = _conn([])
    rel = {
        "tagged_username": "taggeduser",
        "tagged_user_id": "111",
        "tagger_username": "taggeruser",
        "tagger_user_id": "222",
        "platform_post_id": "post-1",
        "shortcode": "abc123",
        "source_url": "https://www.instagram.com/p/abc123/",
    }
    n = asyncio.run(_posts.save_ig_tagged_in(_Pool(conn), [rel, dict(rel)]))
    assert n == 1
    calls = [c for c in conn.execute.await_args_list if "instagram_tagged_in" in c.args[0]]
    assert len(calls) == 1
    sql = calls[0].args[0]
    assert "ON CONFLICT (tagged_user_id, tagger_user_id, platform_post_id) DO NOTHING" in sql
    assert "collected_at" in sql


def test_instagram_tagged_in_drops_rows_missing_core_fields():
    conn = _conn([])
    n = asyncio.run(_posts.save_ig_tagged_in(_Pool(conn), [
        {"tagged_username": "x", "tagger_username": "y", "platform_post_id": "p1"},
        {"tagged_username": "x", "tagged_user_id": "1", "tagger_username": "y", "platform_post_id": ""},
        {"tagged_username": "x", "tagged_user_id": "1", "tagger_username": "y", "platform_post_id": "p2"},
        {"tagged_username": "x", "tagged_user_id": "1", "tagger_username": "x", "tagger_user_id": "1", "platform_post_id": "p3"},
    ]))
    assert n == 0
    assert conn.execute.await_count == 0
