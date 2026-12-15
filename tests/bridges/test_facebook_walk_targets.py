"""Facebook profile walk: the bridge hands the resident FB tab discovered people."""

import pytest

from src.bridges.browser_ingest import targets as targets_mod


class _Conn:
    def __init__(self):
        self.queries = []

    async def fetch(self, query, *args):
        self.queries.append(query)
        if "FROM social_users su" in query:
            return [{"username": "jane.doe"}, {"username": "john.smith"}]
        return []


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self):
        self.conn = _Conn()

    def acquire(self):
        return _Acquire(self.conn)


@pytest.mark.asyncio
async def test_facebook_targets_come_from_discovered_people_missing_profiles():
    pool = _Pool()
    out = await targets_mod._targets_for(pool, "facebook")
    names = [t["username"] for t in (out if isinstance(out, list) else out.get("targets", []))]
    assert names == ["jane.doe", "john.smith"]
    fb_query = next(q for q in pool.conn.queries if "FROM social_users su" in q)
    assert "facebook_profiles" in fb_query and "platform = 'facebook'" in fb_query


def test_facebook_reserved_paths_are_excluded():
    assert {"privacy", "settings", "onthisday", "recover"} <= targets_mod.FB_RESERVED_PATHS
