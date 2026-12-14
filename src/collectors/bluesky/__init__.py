"""Bluesky profile probe (Do Next #3).

The profile feeder resolves usernames with ``com.atproto.identity.resolveHandle``
and queues the returned DID. This collector calls
``app.bsky.actor.getProfile`` with that DID and stores the structured profile.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from src.core.bluesky_stream_canary import (
    run_bluesky_profile_change_stream,
    run_bluesky_stream_canary,
)
from src.core.profile_only_collector import ProfileOnlyCollector, ProfileResult
from src.core.vault import VAULT_ROOT, write_atomic_artifact

logger = logging.getLogger(__name__)

_DID_RE = re.compile(r"(did:plc:[a-z0-9]+)", re.IGNORECASE)


def _parse_indexed_at(value: object) -> datetime | None:
    """Convert the API's RFC 3339 indexedAt string for Postgres timestamptz."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _bluesky_allowed_media_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    host = (urlparse(url).hostname or "").lower()
    return host == "bsky.app" or host.endswith(".bsky.app")


def _bluesky_photo_ext(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        return "gif"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in {b"avif", b"avis"}:
        return "avif"
    return None


def _bluesky_post_images(payload: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return out
    for item in payload.get("feed") or []:
        if not isinstance(item, dict):
            continue
        post = item.get("post") or {}
        embed = post.get("embed") or {}
        images = embed.get("images") or []
        if not images and isinstance(embed.get("media"), dict):
            images = embed["media"].get("images") or []
        author = post.get("author") or {}
        uri = str(post.get("uri") or "")
        rkey = uri.rsplit("/", 1)[-1] if uri else ""
        handle = str(author.get("handle") or "")
        for idx, image in enumerate(images):
            if not isinstance(image, dict):
                continue
            url = image.get("fullsize") or image.get("thumb")
            if not url:
                continue
            out.append({
                "cid": str(post.get("cid") or ""),
                "index": idx,
                "url": str(url),
                "alt": str(image.get("alt") or ""),
                "handle": handle,
                "did": str(author.get("did") or ""),
                "post_url": f"https://bsky.app/profile/{handle}/post/{rkey}" if handle and rkey else None,
            })
    return out



def _bluesky_posts(payload: Any) -> list[dict[str, Any]]:
    """Parse app.bsky.feed.getAuthorFeed payload into post rows."""
    out: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return out
    for item in payload.get("feed") or []:
        if not isinstance(item, dict):
            continue
        post = item.get("post") or {}
        uri = str(post.get("uri") or "")
        if not uri:
            continue
        author = post.get("author") or {}
        record = post.get("record") or {}
        out.append({
            "uri": uri,
            "cid": str(post.get("cid") or ""),
            "did": str(author.get("did") or ""),
            "handle": str(author.get("handle") or ""),
            "text": str(record.get("text") or ""),
            "created_at": _parse_indexed_at(record.get("createdAt")),
            "indexed_at": _parse_indexed_at(post.get("indexedAt")),
            "like_count": post.get("likeCount"),
            "repost_count": post.get("repostCount"),
            "reply_count": post.get("replyCount"),
            "quote_count": post.get("quoteCount"),
            "embed": post.get("embed"),
            "raw": post,
        })
    return out

class BlueskyCollector(ProfileOnlyCollector):
    SOURCE_NAME = "bluesky"
    PROFILE_TABLE = "bluesky_profiles"

    async def run_native_cycle(self) -> dict:
        """Refresh only tracked profiles after a verified stream receipt."""
        canary = await run_bluesky_stream_canary(self.pool)
        stream = await run_bluesky_profile_change_stream(self.pool)
        dids = stream.get("profile_dids") or []
        if self.pool is None:
            return {"processed": 0, "canary": canary, "stream": stream}
        if not dids:
            avatars = await self._download_pending_avatars()
            return {
                "processed": 0, "canary": canary, "stream": stream,
                "avatars_backfilled": avatars,
            }
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT did, username FROM bluesky_profiles WHERE did = ANY($1::text[])
                UNION
                SELECT username AS did, username FROM profile_probe_queue
                 WHERE source='bluesky' AND username = ANY($1::text[])
                """,
                dids,
            )
        tracked = {str(row["did"]): str(row["username"]) for row in rows}
        refreshed = 0
        for did in dids:
            username = tracked.get(did)
            if not username:
                continue
            result = await self.probe_profile(did)
            if result.exists and not result.error:
                await self._upsert_profile(username, result)
                refreshed += 1
        media_downloaded = 0
        for did in dids:
            if did not in tracked or media_downloaded >= 10:
                continue
            try:
                media_downloaded += await self._download_author_post_images(
                    did, limit=10 - media_downloaded,
                )
            except Exception as exc:
                logger.warning("Bluesky author post images failed %s: %s", did, exc)
        return {
            "processed": refreshed, "canary": canary, "stream": stream,
            "media_downloaded": media_downloaded,
        }

    async def _upsert_profile(self, username: str, result: ProfileResult) -> None:
        await super()._upsert_profile(username, result)
        try:
            await self._download_avatar(
                entity_id=str(result.fields.get("did") or username),
                entity_name=username,
                avatar_url=result.fields.get("avatar_url"),
                source_url=f"https://bsky.app/profile/{username}",
            )
        except Exception as exc:
            logger.warning("Bluesky avatar download failed %s: %s", username, exc)
        did = str(result.fields.get("did") or "")
        if did:
            try:
                await self._download_author_post_images(did, limit=0)
            except Exception as exc:
                logger.warning("Bluesky author posts failed %s: %s", username, exc)

    async def _download_avatar(
        self, *, entity_id: str, entity_name: str, avatar_url: Any,
        source_url: str | None = None,
    ) -> bool:
        if not entity_id or not _bluesky_allowed_media_url(avatar_url):
            return False
        from src.core.profile_photo_tracker import ProfilePhotoTracker

        tracker = getattr(self, "_photo_tracker", None)
        if tracker is None:
            tracker = ProfilePhotoTracker(self.pool)
            self._photo_tracker = tracker
        dest_dir = self.media_dir / "profiles"
        changed, path = await tracker.check_and_download(
            str(avatar_url), entity_id, "bluesky", dest_dir,
        )
        if not (changed and path):
            return False
        await self.insert_media_item(
            entity_id=entity_id,
            entity_name=entity_name[:255],
            content_type="profile_photo",
            content_id=f"profile_{entity_id}",
            filename=path.name,
            file_path=str(path),
            file_size=path.stat().st_size,
            sha256=self.sha256_bytes(path.read_bytes()),
            source_url=source_url or str(avatar_url),
            metadata={"vault_artifact": tracker.last_artifact_metadata() or {}},
            collection_surface="native",
        )
        return True

    async def _download_pending_avatars(self, *, limit: int = 10) -> int:
        if self.pool is None:
            return 0
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT did, username, avatar_url
                FROM bluesky_profiles
                WHERE did IS NOT NULL AND avatar_url LIKE 'https://%.bsky.app/%'
                  AND NOT EXISTS (
                      SELECT 1 FROM media_items mi
                      WHERE mi.source = 'bluesky'
                        AND mi.content_type = 'profile_photo'
                        AND mi.content_id = 'profile_' || bluesky_profiles.did
                  )
                ORDER BY probed_at DESC NULLS LAST
                LIMIT $1
                """,
                limit,
            )
        stored = 0
        for row in rows:
            try:
                if await self._download_avatar(
                    entity_id=str(row["did"]),
                    entity_name=str(row["username"] or row["did"]),
                    avatar_url=row["avatar_url"],
                    source_url=f"https://bsky.app/profile/{row['username']}",
                ):
                    stored += 1
            except Exception as exc:
                logger.warning("Bluesky pending avatar download failed %s: %s", row["did"], exc)
        if stored:
            logger.info("Bluesky avatars backfilled %d/%d items", stored, len(rows))
        return stored

    async def _store_remote_photo(
        self, *, entity_id: str, entity_name: str, content_id: str,
        url: str, source_url: str | None, alt: str = "",
    ) -> bool:
        source_url = source_url or url
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Referer": "https://bsky.app/",
        }
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                return False
            data = resp.content
        ext = _bluesky_photo_ext(data)
        if ext is None:
            return False
        filename = self.build_filename(entity_id, entity_name, "photo", content_id, extension=ext)
        meta = {
            "entity_id": entity_id,
            "entity_name": entity_name,
            "content_type": "photo",
            "content_id": content_id,
            "request_url": url,
            "alt": alt,
            "rebuild_target_tables": ["media_items", "bluesky_profiles"],
        }
        artifact = write_atomic_artifact(
            source=self.SOURCE_NAME,
            artifact_id=content_id,
            artifact_kind="media_blob",
            data=data,
            extension=ext,
            metadata={**meta, "filename": filename, "source_url": source_url},
            root=VAULT_ROOT,
        )
        if not artifact.path:
            raise RuntimeError(artifact.error or "vault_artifact_write_failed")
        meta["vault_artifact"] = {
            "ok": artifact.ok,
            "partial": artifact.partial,
            "path": artifact.relative_path,
            "blob_path": artifact.blob_relative_path,
            "sidecar_path": artifact.sidecar.relative_path if artifact.sidecar else None,
            "duplicate_blob": artifact.duplicate_blob,
            "error": artifact.error,
        }
        return await self.insert_media_item(
            entity_id=entity_id,
            entity_name=entity_name[:255],
            content_type="photo",
            content_id=content_id,
            filename=filename,
            file_path=str(artifact.path),
            file_size=artifact.file_size,
            sha256=artifact.sha256,
            source_url=source_url,
            metadata=meta,
            kind="post",
            collection_surface="native",
        )


    async def _upsert_posts(self, payload: Any) -> int:
        """Store author-feed post rows (text/counts) keyed by AT URI."""
        if self.pool is None:
            return 0
        rows = _bluesky_posts(payload)
        if not rows:
            return 0
        stored = 0
        async with self.pool.acquire() as conn:
            for row in rows:
                await conn.execute(
                    """
                    INSERT INTO bluesky_posts
                        (uri, cid, did, handle, text, created_at, indexed_at,
                         like_count, repost_count, reply_count, quote_count,
                         embed, raw)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13::jsonb)
                    ON CONFLICT (uri) DO UPDATE SET
                        text = EXCLUDED.text,
                        like_count = EXCLUDED.like_count,
                        repost_count = EXCLUDED.repost_count,
                        reply_count = EXCLUDED.reply_count,
                        quote_count = EXCLUDED.quote_count,
                        embed = EXCLUDED.embed,
                        raw = EXCLUDED.raw,
                        collected_at = now()
                    """,
                    row["uri"], row["cid"] or None, row["did"] or None,
                    row["handle"] or None, row["text"], row["created_at"],
                    row["indexed_at"], row["like_count"], row["repost_count"],
                    row["reply_count"], row["quote_count"],
                    json.dumps(row["embed"]) if row["embed"] is not None else None,
                    json.dumps(row["raw"]),
                )
                stored += 1
        return stored

    async def _download_author_post_images(self, did: str, *, limit: int = 10) -> int:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(
                "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed",
                params={"actor": did, "limit": 30},
                headers=headers,
            )
            if r.status_code != 200:
                return 0
            payload = r.json()
        await self._upsert_posts(payload)
        stored = 0
        for image in _bluesky_post_images(payload):
            if stored >= limit:
                break
            if not image["cid"] or not _bluesky_allowed_media_url(image["url"]):
                continue
            content_id = f"{image['cid']}_{image['index']}"
            try:
                if await self._store_remote_photo(
                    entity_id=image["did"] or did,
                    entity_name=image["handle"] or did,
                    content_id=content_id,
                    url=image["url"],
                    source_url=image["post_url"],
                    alt=image["alt"],
                ):
                    stored += 1
            except Exception as exc:
                logger.warning("Bluesky post image download failed %s: %s", content_id, exc)
        if stored:
            logger.info("Bluesky post images downloaded: %d for %s", stored, did)
        return stored

    async def probe_profile(self, username: str) -> ProfileResult:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        # Fast path: hit the public API directly with the handle as actor.
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(
                    "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile",
                    params={"actor": username},
                    headers=headers,
                    timeout=10.0,
                )
        except Exception as exc:
            return ProfileResult(exists=False, username=username, fields={},
                                 error=f"http:{type(exc).__name__}")

        if r.status_code == 400:
            # Bluesky returns 400 for "unknown actor" in some cases.
            return ProfileResult(exists=False, username=username, fields={})
        if r.status_code == 404:
            return ProfileResult(exists=False, username=username, fields={})
        if r.status_code >= 400:
            return ProfileResult(exists=False, username=username, fields={},
                                 error=f"http:{r.status_code}")

        try:
            payload = r.json()
        except Exception:
            return ProfileResult(exists=False, username=username, fields={},
                                 error="bad_json")

        did = payload.get("did")
        if not did:
            return ProfileResult(exists=False, username=username, fields={})

        return ProfileResult(
            exists=True,
            username=username,
            fields={
                "did": did,
                "display_name": payload.get("displayName"),
                "bio": payload.get("description"),
                "avatar_url": payload.get("avatar"),
                "follower_count": payload.get("followersCount"),
                "following_count": payload.get("followsCount"),
                "posts_count": payload.get("postsCount"),
                "indexed_at": _parse_indexed_at(payload.get("indexedAt")),
            },
            raw_payload=payload,
        )


__all__ = ["BlueskyCollector"]
