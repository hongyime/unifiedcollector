"""T07: _save_posts resolves authors in one bulk pass per page, not per post.

Fake conn simulates the bulk SQL shapes (unnest upserts, ANY selects) with an
in-memory profile store; the sequential fallback path is exercised with a
conn that has no fetch().
"""
import asyncio

from src.bridges import browser_ingest


class _BaseConn:
    def __init__(self):
        self.executes = []
        self.fetch_calls = []
        self.fetchval_calls = 0
        self.fetchrow_calls = 0
        self.tiktok = {}  # platform_user_id -> [id, username]
        self.ig = {}  # platform_user_id -> [id, username]
        self._seq = 0

    def _next(self):
        self._seq += 1
        return self._seq

    async def fetchval(self, query, *args):
        self.fetchval_calls += 1
        pid, uname = args[0], args[1]
        cur = self.tiktok.setdefault(pid, [self._next(), uname])
        cur[1] = uname
        return cur[0]

    async def fetchrow(self, query, *args):
        self.fetchrow_calls += 1
        return None

    async def execute(self, query, *args):
        self.executes.append((query, args))
        return "INSERT 0 1"


class _BulkConn(_BaseConn):
    def _bulk_tiktok(self, args):
        rows = []
        for pid, uname in zip(args[0], args[1], strict=True):
            cur = self.tiktok.setdefault(pid, [self._next(), uname])
            cur[1] = uname
            rows.append({"platform_user_id": pid, "id": cur[0]})
        return rows

    def _ig_existing(self, args):
        return [
            {"platform_user_id": pid, "id": self.ig[pid][0]}
            for pid in args[0]
            if pid in self.ig
        ]

    def _bulk_ig_insert(self, args):
        rows = []
        for pid, uname in zip(args[0], args[1], strict=True):
            cur = self.ig.setdefault(pid, [self._next(), uname])
            if cur[1] is None:
                cur[1] = uname
            rows.append({"platform_user_id": pid, "id": cur[0]})
        return rows

    def _ig_by_username(self, args):
        wanted = set(args[0])
        return [
            {"lu": pid_id[1].lower(), "id": pid_id[0]}
            for pid_id in self.ig.values()
            if pid_id[1] and pid_id[1].lower() in wanted
        ]

    async def fetch(self, query, *args):
        self.fetch_calls.append((query, args))
        if "tiktok_profiles" in query and "unnest" in query:
            return self._bulk_tiktok(args)
        if "platform_user_id = ANY" in query:
            return self._ig_existing(args)
        if "INSERT INTO instagram_profiles" in query and "unnest" in query:
            return self._bulk_ig_insert(args)
        if "lower(username) = ANY" in query:
            return self._ig_by_username(args)
        raise AssertionError(f"unexpected bulk fetch: {query[:80]}")


class _SeqConn(_BaseConn):
    pass  # no fetch(): forces the sequential fallback path


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def _tt_post(ppid, author, pid=None):
    p = {"platform_post_id": ppid, "author_username": author, "caption": "x"}
    if pid:
        p["author_platform_id"] = pid
    return p


def test_tiktok_authors_resolved_in_one_bulk_pass():
    conn = _BulkConn()
    posts = [
        _tt_post("v1", "alice", "100"),
        _tt_post("v2", "bob", "200"),
        _tt_post("v3", "alice2", "100"),  # repeat author, renamed
    ]
    n = asyncio.run(browser_ingest._save_posts(_Pool(conn), "tiktok", posts))
    assert n == 3
    assert conn.fetchval_calls == 0
    bulk = [c for c in conn.fetch_calls if "tiktok_profiles" in c[0]]
    assert len(bulk) == 1
    assert bulk[0][1][0] == ["100", "200"]
    assert conn.tiktok["100"][1] == "alice2"  # last username wins, as sequential
    assert len(conn.executes) == 3


def test_tiktok_falls_back_sequential_without_fetch():
    conn = _SeqConn()
    assert not hasattr(conn, "fetch")
    posts = [_tt_post("v1", "alice", "100"), _tt_post("v2", "alice", "100")]
    n = asyncio.run(browser_ingest._save_posts(_Pool(conn), "tiktok", posts))
    assert n == 2
    assert conn.fetchval_calls == 2


def test_instagram_stub_created_once_per_uid():
    conn = _BulkConn()
    posts = [
        {"platform_post_id": "111_999", "author_username": "carol", "caption": "a"},
        {"platform_post_id": "222_999", "author_username": "carol2", "caption": "b"},
        {"platform_post_id": "baremedia", "author_username": "dave", "caption": "c"},
    ]
    conn.ig["555"] = ["existing-id", "Dave"]  # no-uid post resolves by username
    n = asyncio.run(browser_ingest._save_posts(_Pool(conn), "instagram", posts))
    assert n == 3
    assert conn.fetchrow_calls == 0 and conn.fetchval_calls == 0
    assert list(conn.ig) == ["555", "999"]
    assert conn.ig["999"][1] == "carol"  # first username stubs, as sequential
    post_args = [a for _, a in conn.executes]
    assert post_args[0][1] == post_args[1][1] == str(conn.ig["999"][0])
    assert post_args[2][1] == "existing-id"


def test_instagram_bare_post_before_stub_post_attaches_to_same_batch_stub():
    # Intentional deviation from sequential (documented in _posts.py): stubs
    # are created before the bare-post username lookup, so this bare post
    # attaches instead of landing NULL as it would sequentially.
    conn = _BulkConn()
    posts = [
        {"platform_post_id": "baremedia", "author_username": "carol", "caption": "first"},
        {"platform_post_id": "111_999", "author_username": "carol", "caption": "second"},
    ]
    n = asyncio.run(browser_ingest._save_posts(_Pool(conn), "instagram", posts))
    assert n == 2
    assert conn.fetchrow_calls == 0 and conn.fetchval_calls == 0
    post_args = [a for _, a in conn.executes]
    assert post_args[0][1] == post_args[1][1] == str(conn.ig["999"][0])
