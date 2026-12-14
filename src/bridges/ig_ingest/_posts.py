"""Post / comment / user persistence.

Split out of ``__init__.py`` (split step 11); re-exported there.
"""
import logging
from ._handles import _derive_handle_from_caption
from ._handles import _enqueue_lemon8_profile_targets
from ._handles import _enqueue_tiktok_profile_targets
from ._handles import _enqueue_x_profile_targets
from ._handles import _ensure_ig_profile
from ._handles import _ig_author_uid
from ._handles import _owner_account_for_follow
from ._handles import _record_x_post_graph
from ._ids import _VERIFIED_FILTER_PLATFORMS
from ._ids import _explicitly_verified_capture
from ._ids import _verify_url
from ._util import _int
from ._util import _num
from src.core.collection_surface import normalize_collection_surface
import json
import re

logger = logging.getLogger("social_ingest")


# ---------------------------------------------------------------------------
# structured post + comment metadata (captions/likes/comments threads)
# ---------------------------------------------------------------------------
async def _batch_resolve_authors(conn, platform, posts):
    # Batch author resolution (T07): one bulk upsert per page instead of
    # one profile round trip per post. Deduped last-username-wins for
    # TikTok (matches sequential ON CONFLICT UPDATE semantics) and
    # first-username stub for Instagram (matches _ensure_ig_profile).
    # One intentional difference: uid stubs are created before the
    # bare-post username lookup, so a bare post earlier in the batch can
    # attach to a same-batch stub (sequential left it NULL).
    # Falls back to the sequential path when the connection has no
    # fetch() (test fakes) or the bulk query fails.
    _tt_bulk: dict | None = None
    _ig_bulk: dict | None = None
    _ig_uname: dict = {}
    if hasattr(conn, "fetch"):
        try:
            if platform == "tiktok":
                _candidates: dict[str, str] = {}
                for _p in posts:
                    if platform in _VERIFIED_FILTER_PLATFORMS and _explicitly_verified_capture(_p):
                        continue
                    if not str(_p.get("platform_post_id") or ""):
                        continue
                    _author = (_p.get("author_username") or "").strip().lstrip("@")
                    if _author:
                        _candidates[str(_p.get("author_platform_id") or _author)] = _author
                if _candidates:
                    _rows = await conn.fetch(
                        """
                        INSERT INTO tiktok_profiles (platform_user_id, username, collected_at, updated_at)
                        SELECT u.pid, u.uname, now(), now()
                        FROM unnest($1::text[], $2::text[]) AS u(pid, uname)
                        ON CONFLICT (platform_user_id) DO UPDATE SET
                           username=EXCLUDED.username, updated_at=now()
                        RETURNING platform_user_id, id
                        """,
                        list(_candidates), list(_candidates.values()),
                    )
                    _tt_bulk = {str(_r["platform_user_id"]): _r["id"] for _r in _rows}
            elif platform == "instagram":
                _uid_unames: dict[str, str | None] = {}
                _usernames: dict[str, None] = {}
                for _p in posts:
                    if platform in _VERIFIED_FILTER_PLATFORMS and _explicitly_verified_capture(_p):
                        continue
                    _ppid = str(_p.get("platform_post_id") or "")
                    if not _ppid:
                        continue
                    _uid = _ig_author_uid(_ppid)
                    if _uid:
                        _uid_unames.setdefault(
                            _uid, _p.get("author_username") or _p.get("username") or None
                        )
                    else:
                        _uname = _p.get("author_username") or _p.get("username") or None
                        if _uname:
                            _usernames[str(_uname).lower()] = None
                _ig_bulk = {}
                if _uid_unames:
                    _rows = await conn.fetch(
                        "SELECT platform_user_id, id FROM instagram_profiles "
                        "WHERE platform_user_id = ANY($1::text[])",
                        list(_uid_unames),
                    )
                    _ig_bulk = {str(_r["platform_user_id"]): str(_r["id"]) for _r in _rows}
                    _missing = [u for u in _uid_unames if u not in _ig_bulk]
                    if _missing:
                        _rows = await conn.fetch(
                            """
                            INSERT INTO instagram_profiles (platform_user_id, username)
                            SELECT u.pid, u.uname FROM unnest($1::text[], $2::text[]) AS u(pid, uname)
                            ON CONFLICT (platform_user_id) DO UPDATE SET
                                username = COALESCE(instagram_profiles.username, EXCLUDED.username)
                            RETURNING platform_user_id, id
                            """,
                            _missing, [_uid_unames[u] for u in _missing],
                        )
                        _ig_bulk.update({str(_r["platform_user_id"]): str(_r["id"]) for _r in _rows})
                if _usernames:
                    _rows = await conn.fetch(
                        "SELECT lower(username) AS lu, id FROM instagram_profiles "
                        "WHERE lower(username) = ANY($1::text[])",
                        list(_usernames),
                    )
                    for _r in _rows:
                        _ig_uname.setdefault(str(_r["lu"]), str(_r["id"]))
        except Exception:
            logger.debug("batch author resolution failed for %s; using sequential path", platform, exc_info=True)
            _tt_bulk = None
            _ig_bulk = None
            _ig_uname = {}
    return _tt_bulk, _ig_bulk, _ig_uname


async def _resolve_profile_id(conn, platform, p, ppid, author, tt_bulk, ig_bulk, ig_uname):
    if platform == "tiktok":
        _tt_key = str(p.get("author_platform_id") or author)
        profile_id = tt_bulk.get(_tt_key) if tt_bulk is not None else None
        if profile_id is None:
            profile_id = await conn.fetchval(
                """
                INSERT INTO tiktok_profiles (platform_user_id, username, collected_at, updated_at)
                VALUES ($1,$2,now(),now())
                ON CONFLICT (platform_user_id) DO UPDATE SET
                   username=EXCLUDED.username, updated_at=now()
                RETURNING id
                """,
                _tt_key, author,
            )
        return profile_id
    profile_id = None
    _resolved = False
    if ig_bulk is not None:
        _uid = _ig_author_uid(ppid)
        if _uid:
            if _uid in ig_bulk:
                profile_id, _resolved = ig_bulk[_uid], True
        else:
            _uname = p.get("author_username") or p.get("username") or None
            if _uname and str(_uname).lower() in ig_uname:
                profile_id, _resolved = ig_uname[str(_uname).lower()], True
    if not _resolved:
        profile_id = await _ensure_ig_profile(conn, ppid, p)
    return profile_id


async def _save_posts(pool, platform, posts, collection_surface: str = "unknown") -> int:
    """Upsert post metadata (caption, engagement, hashtags, mentions) into the
    platform's posts table. TikTok browser rows are first-party embedded state,
    used when its raw extractor is challenge-blocked."""
    if platform not in ("instagram", "threads", "facebook", "x", "tiktok"):
        return 0
    n = 0
    default_surface = normalize_collection_surface(collection_surface)
    posts = list(posts)
    async with pool.acquire() as conn:
        _tt_bulk, _ig_bulk, _ig_uname = await _batch_resolve_authors(conn, platform, posts)
        _pending: list[tuple[str, tuple]] = []

        async def _exec(sql, *args):
            _pending.append((sql, args))

        for p in posts:
            if platform in _VERIFIED_FILTER_PLATFORMS and _explicitly_verified_capture(p):
                continue
            ppid = str(p.get("platform_post_id") or "")
            if not ppid:
                continue
            post_metadata = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
            post_surface = normalize_collection_surface(
                p.get("collection_surface") or post_metadata.get("collection_surface") or default_surface
            )
            # stamp a canonical, openable verification URL + correct shortcode into
            # metadata (overrides any wrong/long "code" the extension may have sent).
            vurl = _verify_url(platform, ppid)
            if vurl:
                _md = p.get("metadata")
                if not isinstance(_md, dict):
                    _md = {}
                _md["verify_url"] = vurl
                _md["shortcode"] = vurl.rstrip("/").rsplit("/", 1)[-1]
                p["metadata"] = _md
            try:
                if platform == "tiktok":
                    author = (p.get("author_username") or "").strip().lstrip("@")
                    if not author:
                        continue
                    profile_id = await _resolve_profile_id(conn, platform, p, ppid, author, _tt_bulk, _ig_bulk, _ig_uname)
                    await _exec(
                        """
                        INSERT INTO tiktok_posts
                          (platform_post_id, profile_id, video_url, cover_image_url, title, description,
                           hashtags, mentions, challenges, music_id, music_title, music_author, music_duration,
                           duet_enabled, stitch_enabled, view_count, like_count, comment_count, share_count,
                           duration, create_time, collected_at, metadata, collection_surface)
                        VALUES ($1,$2,$3,$4,$5,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,
                                to_timestamp($20),now(),$21::jsonb,$22)
                        ON CONFLICT (platform_post_id) DO UPDATE SET
                           profile_id=COALESCE(tiktok_posts.profile_id, EXCLUDED.profile_id),
                           video_url=COALESCE(EXCLUDED.video_url, tiktok_posts.video_url),
                           cover_image_url=COALESCE(EXCLUDED.cover_image_url, tiktok_posts.cover_image_url),
                           title=EXCLUDED.title, description=EXCLUDED.description, hashtags=EXCLUDED.hashtags,
                           mentions=EXCLUDED.mentions, challenges=EXCLUDED.challenges,
                           music_id=COALESCE(EXCLUDED.music_id, tiktok_posts.music_id),
                           music_title=COALESCE(EXCLUDED.music_title, tiktok_posts.music_title),
                           music_author=COALESCE(EXCLUDED.music_author, tiktok_posts.music_author),
                           music_duration=COALESCE(EXCLUDED.music_duration, tiktok_posts.music_duration),
                           duet_enabled=EXCLUDED.duet_enabled, stitch_enabled=EXCLUDED.stitch_enabled,
                           view_count=EXCLUDED.view_count, like_count=EXCLUDED.like_count,
                           comment_count=EXCLUDED.comment_count, share_count=EXCLUDED.share_count,
                           duration=COALESCE(EXCLUDED.duration, tiktok_posts.duration),
                           create_time=COALESCE(EXCLUDED.create_time, tiktok_posts.create_time),
                           collected_at=now(), metadata=tiktok_posts.metadata || EXCLUDED.metadata,
                           collection_surface=COALESCE(EXCLUDED.collection_surface, tiktok_posts.collection_surface)
                        """,
                        ppid, profile_id, p.get("video_url"), p.get("cover_image_url"), p.get("caption"),
                        p.get("hashtags") or [], p.get("mentions") or [], p.get("challenges") or [],
                        p.get("music_id"), p.get("music_title"), p.get("music_author"), _int(p.get("music_duration")),
                        bool(p.get("duet_enabled")), bool(p.get("stitch_enabled")), _int(p.get("view_count")),
                        _int(p.get("likes_count")), _int(p.get("comments_count")), _int(p.get("share_count")),
                        _int(p.get("duration")), _num(p.get("taken_at")), json.dumps(p.get("metadata") or {}),
                        post_surface,
                    )
                elif platform == "instagram":
                    # Root-cause fix (NULL-FK bug): resolve/create the author
                    # profile and attach profile_id at insert time so the post is
                    # never orphaned. COALESCE on UPDATE so a later collection that
                    # already set profile_id is never clobbered back to NULL.
                    profile_id = await _resolve_profile_id(conn, platform, p, ppid, None, _tt_bulk, _ig_bulk, _ig_uname)
                    await _exec(
                        """
                        INSERT INTO instagram_posts
                          (id, platform_post_id, profile_id, media_type, caption, hashtags, mentions,
                           location_name, location_lat, location_lng, music_title, music_author,
                           likes_count, comments_count, video_duration,
                           platform_created_at, collected_at, metadata, collection_surface)
                        VALUES (gen_random_uuid(),$1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,
                                to_timestamp($15), now(), $16::jsonb, $17)
                        ON CONFLICT (platform_post_id) DO UPDATE SET
                           profile_id=COALESCE(instagram_posts.profile_id, EXCLUDED.profile_id),
                           caption=EXCLUDED.caption, likes_count=EXCLUDED.likes_count,
                           comments_count=EXCLUDED.comments_count, hashtags=EXCLUDED.hashtags,
                           mentions=EXCLUDED.mentions, location_name=EXCLUDED.location_name,
                           location_lat=COALESCE(EXCLUDED.location_lat, instagram_posts.location_lat),
                           location_lng=COALESCE(EXCLUDED.location_lng, instagram_posts.location_lng),
                           music_title=COALESCE(EXCLUDED.music_title, instagram_posts.music_title),
                           music_author=COALESCE(EXCLUDED.music_author, instagram_posts.music_author),
                           collected_at=now(), metadata=EXCLUDED.metadata,
                           collection_surface=CASE WHEN EXCLUDED.collection_surface='unknown'
                                                   THEN instagram_posts.collection_surface
                                                   ELSE EXCLUDED.collection_surface END
                        """,
                        ppid, profile_id, p.get("media_type"), p.get("caption"),
                        p.get("hashtags") or [], p.get("mentions") or [],
                        p.get("location"), _num(p.get("location_lat")), _num(p.get("location_lng")),
                        p.get("music_title"), p.get("music_author"),
                        _int(p.get("likes_count")), _int(p.get("comments_count")),
                        _int(p.get("video_duration")), _num(p.get("taken_at")),
                        json.dumps(p.get("metadata") or {}), post_surface,
                    )
                elif platform == "x":
                    await _exec(
                        """
                        INSERT INTO x_posts
                          (platform_post_id, author_username, caption, hashtags, mentions,
                           likes_count, comments_count, reposts_count, quote_count, views_count,
                           media_type, platform_created_at, collected_at, metadata, collection_surface)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,to_timestamp($12),now(),$13::jsonb,$14)
                        ON CONFLICT (platform_post_id) DO UPDATE SET
                           caption=EXCLUDED.caption, likes_count=EXCLUDED.likes_count,
                           comments_count=EXCLUDED.comments_count, reposts_count=EXCLUDED.reposts_count,
                           quote_count=EXCLUDED.quote_count, views_count=EXCLUDED.views_count,
                           hashtags=EXCLUDED.hashtags, mentions=EXCLUDED.mentions,
                           media_type=COALESCE(EXCLUDED.media_type, x_posts.media_type),
                           platform_created_at=COALESCE(EXCLUDED.platform_created_at, x_posts.platform_created_at),
                           collected_at=now(), metadata=x_posts.metadata || EXCLUDED.metadata,
                           collection_surface=CASE WHEN EXCLUDED.collection_surface='unknown'
                                                   THEN x_posts.collection_surface
                                                   ELSE EXCLUDED.collection_surface END
                        """,
                        ppid, p.get("author_username"), p.get("caption"),
                        p.get("hashtags") or [], p.get("mentions") or [],
                        _int(p.get("likes_count")), _int(p.get("comments_count")), _int(p.get("reposts_count")),
                        _int(p.get("quote_count")), _int(p.get("views_count")), p.get("media_type"),
                        _num(p.get("taken_at")), json.dumps(p.get("metadata") or {}), post_surface,
                    )
                    await _record_x_post_graph(conn, ppid, p)
                else:  # threads / facebook
                    table = "threads_posts" if platform == "threads" else "facebook_posts"
                    extra_col = "reposts_count" if platform == "threads" else "shares_count"
                    # Self-heal: the threads/facebook extension scraper sometimes
                    # leaves author_username empty and puts "<handle>\n<time>\n..."
                    # in the caption. Recover the handle so the row isn't orphaned
                    # (was ~56% of threads posts). See _derive_handle_from_caption.
                    if not p.get("author_username"):
                        _h = _derive_handle_from_caption(p.get("caption"))
                        if _h:
                            p["author_username"] = _h
                    await _exec(
                        f"""
                        INSERT INTO {table}
                          (platform_post_id, author_username, caption, hashtags, mentions,
                           likes_count, comments_count, {extra_col}, media_type,
                           platform_created_at, collected_at, metadata, collection_surface)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,to_timestamp($10),now(),$11::jsonb,$12)
                        ON CONFLICT (platform_post_id) DO UPDATE SET
                           author_username=COALESCE(NULLIF(EXCLUDED.author_username, ''), {table}.author_username),
                           caption=COALESCE(NULLIF(EXCLUDED.caption, ''), {table}.caption),
                           hashtags=CASE WHEN cardinality(EXCLUDED.hashtags) > 0 THEN EXCLUDED.hashtags ELSE {table}.hashtags END,
                           mentions=CASE WHEN cardinality(EXCLUDED.mentions) > 0 THEN EXCLUDED.mentions ELSE {table}.mentions END,
                           likes_count=COALESCE(EXCLUDED.likes_count, {table}.likes_count),
                           comments_count=COALESCE(EXCLUDED.comments_count, {table}.comments_count),
                           {extra_col}=COALESCE(EXCLUDED.{extra_col}, {table}.{extra_col}),
                           media_type=COALESCE(EXCLUDED.media_type, {table}.media_type),
                           platform_created_at=COALESCE(EXCLUDED.platform_created_at, {table}.platform_created_at),
                           collected_at=now(),
                           metadata=COALESCE({table}.metadata, '{{}}'::jsonb) || EXCLUDED.metadata,
                           collection_surface=CASE WHEN EXCLUDED.collection_surface='unknown'
                                                   THEN {table}.collection_surface
                                                   ELSE EXCLUDED.collection_surface END
                        """,
                        ppid, p.get("author_username"), p.get("caption"),
                        p.get("hashtags") or [], p.get("mentions") or [],
                        _int(p.get("likes_count")), _int(p.get("comments_count")),
                        _int(p.get("reposts_count") if platform == "threads" else p.get("shares_count")),
                        p.get("media_type"), _num(p.get("taken_at")),
                        json.dumps(p.get("metadata") or {}), post_surface,
                    )
            except Exception:
                logger.debug("save post failed %s/%s", platform, ppid, exc_info=True)
        # Batched flush grouped by SQL; per-item fallback preserves isolation.
        _groups: dict[str, list[tuple]] = {}
        for _sql, _args in _pending:
            _groups.setdefault(_sql, []).append(_args)
        for _sql, _arglist in _groups.items():
            try:
                await conn.executemany(_sql, _arglist)
                n += len(_arglist)
            except Exception:
                for _args in _arglist:
                    try:
                        await conn.execute(_sql, *_args)
                        n += 1
                    except Exception:
                        logger.debug("save post failed %s (batched fallback)", platform, exc_info=True)
    return n


_IG_PK_OWNER_RE = re.compile(r"^\d+_\d+$")


async def _resolve_ig_comment_post(conn, post_pid: str):
    """Find the instagram_posts row a comment batch belongs to.

    instagram_posts is keyed both as "<media_pk>_<owner_pk>" (older/API rows)
    and as a bare "<media_pk>" (newer feed rows). Match either shape. If the
    post has never been stored (post-page comments harvested during a media
    revisit), create a minimal row keyed "<media_pk>_<owner_pk>" with its author
    profile stub — ON CONFLICT DO NOTHING, so it never clobbers a real post and
    the regular post path enriches it later. Without a post row the comment has
    no post context at all (instagram_comments has no post-key column)."""
    pid = (post_pid or "").strip()
    if not pid:
        return None
    pk = pid.split("_", 1)[0]
    post_uuid = await conn.fetchval(
        """
        SELECT id FROM instagram_posts
         WHERE platform_post_id = $1
            OR platform_post_id = $2
            OR (platform_post_id LIKE $2 || '!_%' ESCAPE '!' AND $1 = $2)
         ORDER BY (platform_post_id = $1) DESC
         LIMIT 1
        """,
        pid, pk,
    )
    if post_uuid or not _IG_PK_OWNER_RE.match(pid):
        return post_uuid
    profile_id = await _ensure_ig_profile(conn, pid, {})
    await conn.execute(
        """
        INSERT INTO instagram_posts
          (id, platform_post_id, profile_id, collected_at, metadata, collection_surface)
        VALUES (gen_random_uuid(), $1, $2::uuid, now(), $3::jsonb, $4)
        ON CONFLICT (platform_post_id) DO NOTHING
        """,
        pid, profile_id, json.dumps({"source": "comment_post_stub"}),
        normalize_collection_surface("detail_page"),
    )
    return await conn.fetchval("SELECT id FROM instagram_posts WHERE platform_post_id = $1", pid)


async def _save_comments(pool, platform, post_pid, comments) -> int:
    """Upsert browser-visible comment threads, linked to their post."""
    if platform not in ("instagram", "tiktok"):
        return 0
    n = 0
    async with pool.acquire() as conn:
        ig_post_uuid = None
        if platform == "instagram":
            try:
                ig_post_uuid = await _resolve_ig_comment_post(conn, str(post_pid or ""))
            except Exception:
                logger.warning("instagram comment post resolve failed %s", post_pid, exc_info=True)
        for c in comments:
            cpid = str(c.get("platform_comment_id") or "")
            if not cpid:
                continue
            try:
                if platform == "tiktok":
                    await conn.execute(
                        """
                        INSERT INTO tiktok_comments
                          (platform_comment_id, post_id, author_username, author_nickname, author_avatar_url,
                           text, like_count, reply_count, parent_comment_id, platform_created_at, collected_at)
                        VALUES ($1, (SELECT id FROM tiktok_posts WHERE platform_post_id=$2),
                                $3,$4,$5,$6,$7,$8,$9,to_timestamp($10),now())
                        ON CONFLICT (platform_comment_id) DO UPDATE SET
                           text=EXCLUDED.text, like_count=EXCLUDED.like_count,
                           reply_count=EXCLUDED.reply_count,
                           parent_comment_id = COALESCE(EXCLUDED.parent_comment_id, tiktok_comments.parent_comment_id),
                           collected_at=now()
                        """,
                        cpid, str(post_pid or ""), c.get("author_username"), c.get("author_nickname"),
                        c.get("author_avatar_url"), c.get("text"), _int(c.get("like_count")),
                        _int(c.get("reply_count")), c.get("parent_comment_id"), _num(c.get("created_at")),
                    )
                else:
                    await conn.execute(
                        """
                        INSERT INTO instagram_comments
                      (id, platform_comment_id, post_id, author_username, author_platform_id,
                       text, like_count, parent_comment_id, is_reply, platform_created_at, collected_at)
                    VALUES (gen_random_uuid(),$1,$2::uuid,
                       $3,$4,$5,$6,$7,$8,to_timestamp($9),now())
                    ON CONFLICT (platform_comment_id) DO UPDATE SET
                       post_id = COALESCE(instagram_comments.post_id, EXCLUDED.post_id),
                       text = EXCLUDED.text, like_count = EXCLUDED.like_count, collected_at = now()
                        """,
                        cpid, ig_post_uuid, c.get("author_username"), c.get("author_platform_id"),
                        c.get("text"), _int(c.get("like_count")), c.get("parent_comment_id"),
                        bool(c.get("is_reply")), _num(c.get("created_at")),
                    )
                n += 1
            except Exception:
                logger.debug("save comment failed %s", cpid, exc_info=True)
    return n


async def save_ig_tagged_in(pool, relationships) -> int:
    """Persist explicit Instagram tagged_in pairs idempotently."""
    rows = []
    seen = set()
    for rel in relationships or []:
        if not isinstance(rel, dict):
            continue
        tagged_username = str(rel.get("tagged_username") or "").strip().lstrip("@")
        tagged_user_id = str(rel.get("tagged_user_id") or "").strip()
        tagger_username = str(rel.get("tagger_username") or "").strip().lstrip("@")
        tagger_user_id = str(rel.get("tagger_user_id") or "").strip()
        platform_post_id = str(rel.get("platform_post_id") or "").strip()
        if not tagged_username or not tagged_user_id or not tagger_username or not tagger_user_id or not platform_post_id:
            continue
        if tagger_user_id == tagged_user_id:
            continue
        key = (tagged_user_id, tagger_user_id, platform_post_id)
        if key in seen:
            continue
        seen.add(key)
        rows.append((
            tagged_username,
            tagged_user_id,
            tagger_username,
            tagger_user_id or None,
            platform_post_id,
            (str(rel.get("shortcode") or "").strip() or None),
            (str(rel.get("source_url") or "").strip() or None),
        ))
    if not rows:
        return 0
    sql = """
    INSERT INTO instagram_tagged_in (
        tagged_username, tagged_user_id, tagger_username, tagger_user_id,
        platform_post_id, shortcode, source_url, collected_at
    )
    VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
    ON CONFLICT (tagged_user_id, tagger_user_id, platform_post_id) DO NOTHING
    """
    async with pool.acquire() as conn:
        if len(rows) == 1:
            await conn.execute(sql, *rows[0])
        else:
            try:
                await conn.executemany(sql, rows)
            except Exception:
                logger.debug("ig tagged_in batch failed; retrying rows", exc_info=True)
                for row in rows:
                    try:
                        await conn.execute(sql, *row)
                    except Exception:
                        logger.debug("ig tagged_in row failed key=%s", row[1], exc_info=True)
    return len(rows)


# ---------------------------------------------------------------------------
# universal user registry — every user/id we encounter anywhere (follows graph,
# comment authors, tagged users, post authors, reactors) lands in social_users.
# ---------------------------------------------------------------------------
# A Threads handle IS the same Meta account's Instagram handle. So real people we
# see on Threads (your Following feed, comment authors, etc.) are scrapeable on
# Instagram — which IS target/profile-driven. Cross-seed them into the IG spider
# queue. Gated to non-"foryou" contexts so we don't import algorithmic brand spam.
async def _cross_seed_instagram(conn, usernames, source) -> int:
    clean = sorted({
        (uname or "").strip().lstrip("@")
        for uname in usernames
        if (uname or "").strip().lstrip("@") and len((uname or "").strip().lstrip("@")) <= 30
    })
    if not clean:
        return 0
    try:
        added = int(await conn.fetchval(
            """
            WITH input(username) AS (
                SELECT DISTINCT unnest($1::text[])
            ),
            inserted AS (
                INSERT INTO instagram_spider_targets (username, hop, discovered_from)
                SELECT username, 1, $2
                FROM input
                ON CONFLICT (username) DO NOTHING
                RETURNING 1
            )
            SELECT count(*) FROM inserted
            """,
            clean,
            source,
        ) or 0)
    except Exception:
        logger.debug("cross-seed ig target batch failed", exc_info=True)
        added = 0
        for uname in clean:
            try:
                res = await conn.execute(
                    """
                    INSERT INTO instagram_spider_targets (username, hop, discovered_from)
                    VALUES ($1, 1, $2)
                    ON CONFLICT (username) DO NOTHING
                    """,
                    uname, source,
                )
                if res.endswith("1"):
                    added += 1
            except Exception:
                logger.debug("cross-seed ig target failed %s", uname, exc_info=True)
    if added:
        logger.info("cross-seed instagram <- %s: +%d real handles", source, added)
    return added


def _normalize_user_rows(platform, users):
    """Normalize raw user payloads into social_users row dicts, dropping verified captures."""
    rows = []
    for u in users:
        if isinstance(u, str):
            u = {"username": u}
        if not isinstance(u, dict):
            continue
        if platform in _VERIFIED_FILTER_PLATFORMS and _explicitly_verified_capture(u):
            continue
        user_id = u.get("user_id") or u.get("pk") or u.get("id")
        username = (u.get("username") or "").strip().lstrip("@") or None
        uid = str(user_id) if user_id else username
        if not uid:
            continue
        rows.append({
            "uid": uid,
            "user_id": str(user_id) if user_id else None,
            "username": username,
            "display_name": u.get("display_name") or u.get("full_name") or None,
            "profile_photo_url": (
                u.get("profile_pic_url")
                or u.get("profile_photo_url")
                or u.get("avatar_url")
                or None
            ),
            "source_record_id": str(
                u.get("source_record_id") or u.get("post_id")
                or u.get("comment_id") or ""
            ).strip() or None,
        })
    return rows


async def _upsert_social_users(conn, platform, rows, user_args):
    """Batch upsert social_users; per-row fallback. Returns (n, successful_rows)."""
    successful_rows = rows
    n = 0
    try:
        await conn.executemany(_SOCIAL_USERS_UPSERT_SQL, user_args)
        n = len(rows)
    except Exception:
        logger.debug("record users batch failed %s/%d", platform, len(rows), exc_info=True)
        successful_rows = []
        for r, args in zip(rows, user_args, strict=False):
            try:
                await conn.execute(_SOCIAL_USERS_UPSERT_SQL, *args)
                successful_rows.append(r)
                n += 1
            except Exception:
                logger.debug("record user failed %s", r["uid"], exc_info=True)
    return n, successful_rows


async def _upsert_follow_edges(conn, platform, rows, edge_args, owner_account, direction) -> None:
    """Upsert follow_edges + normalized spider_graph_edges. Never raises."""
    if not edge_args:
        return
    try:
        await conn.executemany(_FOLLOW_EDGES_UPSERT_SQL, edge_args)
    except Exception:
        logger.debug("record follow edges batch failed %s/%d", platform, len(edge_args), exc_info=True)
        for args in edge_args:
            try:
                await conn.execute(_FOLLOW_EDGES_UPSERT_SQL, *args)
            except Exception:
                logger.debug("record follow edge failed %s", args[2], exc_info=True)
    if edge_args and owner_account and direction:
        try:
            from src.core.spider_graph_store import shared_spider_enabled

            if shared_spider_enabled(platform):
                graph_args = [
                    (
                        platform,
                        owner_account,
                        r["uid"],
                        direction,
                        "browser_visible_follow",
                        0,
                        json.dumps({"target_username": r["username"]}),
                    )
                    for r in rows
                ]
                await conn.executemany(
                    """
                    INSERT INTO spider_graph_edges (
                        platform, source_node_id, target_node_id, edge_type,
                        discovery_type, hop_distance, source_metadata,
                        first_seen_at, last_seen_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, NOW(), NOW())
                    ON CONFLICT (platform, source_node_id, target_node_id, edge_type)
                    DO UPDATE SET
                        discovery_type = EXCLUDED.discovery_type,
                        source_metadata = spider_graph_edges.source_metadata || EXCLUDED.source_metadata,
                        last_seen_at = NOW()
                    """,
                    graph_args,
                )
        except Exception:
            logger.debug(
                "record normalized visible graph failed platform=%s",
                platform,
                exc_info=True,
            )


async def _enqueue_profile_targets(conn, platform, usernames, ctx, context_value, target_metadata) -> None:
    """Enqueue per-platform profile targets for the recorded users. Never raises."""
    try:
        if platform == "x" and usernames:
            if ctx == "follow":
                source, priority = "following", 95
            elif ctx == "follower":
                source, priority = "follower", 85
            elif ctx == "author":
                source, priority = "author", 75
            else:
                source, priority = ctx[:64], 60
            await _enqueue_x_profile_targets(conn, usernames, source, priority, target_metadata)
        elif platform == "tiktok" and usernames:
            if ctx in {"follow", "following"}:
                source, priority = "following", 2
            elif ctx == "follower":
                source, priority = "follower", 3
            elif ctx in {"author", "profile", "post"}:
                source, priority = ctx, 3
            else:
                source, priority = ctx[:50], 4
            await _enqueue_tiktok_profile_targets(conn, usernames, source, priority, target_metadata)
        elif platform == "lemon8" and usernames:
            if ctx in {"author", "profile", "post"}:
                source, priority = ctx, 2
            elif ctx in {"follow", "following"}:
                source, priority = "following", 2
            elif ctx == "follower":
                source, priority = "follower", 3
            else:
                source, priority = ctx[:50], 4
            await _enqueue_lemon8_profile_targets(conn, usernames, source, priority, target_metadata)
    except Exception:
        logger.debug("post-user enqueue failed platform=%s context=%s", platform, context_value, exc_info=True)


async def _persist_shared_discovery(conn, platform, successful_rows, ctx, context_value, owner_account) -> None:
    """Persist shared-spider discovery targets for x/threads/facebook. Never raises."""
    if platform not in {"x", "threads", "facebook"} or not successful_rows:
        return
    try:
        from src.core.spider_discovery_store import persist_discovery_target
        from src.core.spider_graph_store import shared_spider_enabled, bounded_limit

        if shared_spider_enabled(platform):
            max_targets = bounded_limit(
                "SOCIAL_SHARED_DISCOVERY_MAX_PER_CAPTURE", 50, maximum=100
            )
            confidence_by_context = {
                "follow": 0.95,
                "following": 0.95,
                "follower": 0.95,
                "profile": 0.9,
                "author": 0.75,
                "comment": 0.65,
                "foryou": 0.6,
            }
            context_key = ctx
            discovery_type = (
                "browser_foryou_author"
                if context_key == "foryou"
                else f"browser_{context_key}_account"
            )[:64]
            post_tables = {
                "x": "x_posts",
                "threads": "threads_posts",
                "facebook": "facebook_posts",
            }
            for r in successful_rows[:max_targets]:
                target_id = r["user_id"] or r["username"]
                if not target_id:
                    continue
                source_record_id = r.get("source_record_id")
                source_table = post_tables[platform] if source_record_id else "social_users"
                if not source_record_id:
                    source_record_id = f"{platform}:{r['uid']}"
                await persist_discovery_target(
                    conn,
                    platform,
                    str(target_id),
                    target_type="account",
                    discovery_type=discovery_type,
                    source_table=source_table,
                    source_record_id=source_record_id,
                    confidence=confidence_by_context.get(context_key, 0.55),
                    priority=60,
                    source_metadata={
                        "capture_context": context_value,
                        "owner_account": owner_account,
                        "username": r["username"],
                    },
                    max_pending=bounded_limit(
                        f"{platform.upper()}_SHARED_SPIDER_MAX_PENDING",
                        300,
                        maximum=3000,
                    ),
                )
    except Exception:
        logger.debug(
            "browser shared discovery write skipped platform=%s context=%s",
            platform,
            context_value,
            exc_info=True,
        )


async def _record_users(pool, platform, users, context, owner=None) -> int:
    if not users:
        return 0
    context_value = str(context or "seen")[:64]
    cross_handles = []  # threads handles to push into the IG spider queue
    # PER-ACCOUNT follow graph: when the extension sends an owner (the logged-in
    # account) with a follow/follower context, also record a directional edge in
    # follow_edges so each of your accounts' graphs is distinct (multi-account).
    owner_account, direction = _owner_account_for_follow(platform, context, owner)
    owner_account = str(owner_account) if owner_account else None
    rows = _normalize_user_rows(platform, users)
    if not rows:
        return 0

    user_args = [
        (
            platform,
            r["uid"],
            r["user_id"],
            r["username"],
            r["display_name"],
            r["profile_photo_url"],
            [context_value],
        )
        for r in rows
    ]
    edge_args = [
        (platform, owner_account, r["uid"], direction, r["username"])
        for r in rows
        if owner_account and direction
    ]
    n = 0
    async with pool.acquire() as conn:
        n, successful_rows = await _upsert_social_users(conn, platform, rows, user_args)
        await _upsert_follow_edges(conn, platform, rows, edge_args, owner_account, direction)
        usernames = [r["username"] for r in successful_rows if r["username"]]
        ctx = re.sub(r"[\s_-]+", "", context_value.lower())
        target_metadata = {
            "source": "social_users",
            "context": context_value,
            "owner_account": owner_account,
        }
        await _enqueue_profile_targets(conn, platform, usernames, ctx, context_value, target_metadata)
        await _persist_shared_discovery(conn, platform, successful_rows, ctx, context_value, owner_account)
        if platform == "threads" and ctx != "foryou":
            cross_handles.extend(usernames)
        if cross_handles:
            await _cross_seed_instagram(conn, cross_handles, "threads:" + (context_value or "feed"))
    return n




_SOCIAL_USERS_UPSERT_SQL = """
INSERT INTO social_users (platform, uid, platform_user_id, username, display_name, profile_photo_url, contexts)
VALUES ($1,$2,$3,$4,$5,$6,$7)
ON CONFLICT (platform, uid) DO UPDATE SET
   last_seen = now(),
   times_seen = social_users.times_seen + 1,
   username = COALESCE(EXCLUDED.username, social_users.username),
   platform_user_id = COALESCE(EXCLUDED.platform_user_id, social_users.platform_user_id),
   display_name = COALESCE(EXCLUDED.display_name, social_users.display_name),
   profile_photo_url = COALESCE(EXCLUDED.profile_photo_url, social_users.profile_photo_url),
   contexts = (SELECT array_agg(DISTINCT c) FROM unnest(social_users.contexts || EXCLUDED.contexts) AS c)
"""


_FOLLOW_EDGES_UPSERT_SQL = """
INSERT INTO follow_edges
    (platform, owner_account, target_uid, direction, target_username, first_seen, last_seen)
VALUES ($1, $2, $3, $4, $5, now(), now())
ON CONFLICT (platform, owner_account, target_uid, direction) DO UPDATE SET
    last_seen = now(),
    target_username = COALESCE(EXCLUDED.target_username, follow_edges.target_username)
"""


# Public aliases — routes/generic.py imports these names.
record_users = _record_users
save_comments = _save_comments
save_posts = _save_posts
