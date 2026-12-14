"""Bluesky author-feed post parsing (Phase 2 F2c)."""
from src.collectors.bluesky import _bluesky_posts

PAYLOAD = {
    "feed": [
        {
            "post": {
                "uri": "at://did:plc:x/app.bsky.feed.post/abc",
                "cid": "cid1",
                "author": {"did": "did:plc:x", "handle": "alice.test"},
                "record": {"text": "hello sky", "createdAt": "2026-12-14T10:00:00Z"},
                "indexedAt": "2026-12-14T10:01:00Z",
                "likeCount": 3,
                "repostCount": 1,
                "replyCount": 2,
                "quoteCount": 0,
                "embed": {"$type": "app.bsky.embed.images#view"},
            }
        },
        {"post": {"author": {"did": "did:plc:y"}}},  # no uri -> skipped
    ]
}


def test_bluesky_posts_parses_rows_and_skips_uriless():
    rows = _bluesky_posts(PAYLOAD)
    assert len(rows) == 1
    row = rows[0]
    assert row["uri"] == "at://did:plc:x/app.bsky.feed.post/abc"
    assert row["text"] == "hello sky"
    assert row["like_count"] == 3
    assert row["created_at"] is not None
    assert row["indexed_at"] is not None


def test_bluesky_posts_empty_on_garbage():
    assert _bluesky_posts(None) == []
    assert _bluesky_posts({"feed": "nope"}) == []
