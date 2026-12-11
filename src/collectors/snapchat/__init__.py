"""Snapchat profile probe (Do Next #3).

URL: https://snapchat.com/add/<username> (public, unauthenticated).
Extracts display_name, bitmoji URL, and Bitmoji version number
(Griffin's rollback technique - version integer in the URL indicates
which avatar iteration is current; older versions accessible by
decrementing).

Source: tools.myosint.training "Snapchat User ID Bookmarklet" +
"Snapchat Bitmoji Historical Avatar Viewer".
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

from src.core.dynamic_cooldown import get_dynamic_cooldown, record_dynamic_cooldown
from src.core.profile_only_collector import ProfileOnlyCollector, ProfileResult
from src.core.vault import VAULT_ROOT, write_atomic_artifact
from src.collectors.native_platform_scrape import (
    claim_native_target,
    finish_native_target,
    seed_native_targets,
    snapchat_storage_target as _snapchat_storage_target,
)

logger = logging.getLogger(__name__)

_BITMOJI_URL_RE = re.compile(r'"bitmoji"\s*:\s*{[^}]*"avatar"\s*:\s*"((?:[^"\\]|\\.)*?)"')
_BITMOJI_VER_RE = re.compile(r"_(\d+)\.webp")
_DISPLAY_NAME_RE = re.compile(r'"displayName"\s*:\s*"((?:[^"\\]|\\.)*?)"')
_SNAP_SCORE_RE = re.compile(r'"snapScore"\s*:\s*(\d+)')
_NEXT_DATA_RE = re.compile(r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S)
_PUBLIC_PATH_RE = re.compile(r"^/(?:discover|spotlight|@[A-Za-z0-9._-]{1,100}|add/[A-Za-z0-9._-]{1,100}|profile/[A-Za-z0-9._-]{1,100})/?$")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_PUBLIC_REDIRECTS = 5
_VERIFIED_FLAGS = (
    "verified", "isVerified", "is_verified", "is_blue_verified",
    # Snapchat's current public-profile schema marks official/creator profiles
    # with `badge` (int 1) and sometimes `official` (bool) rather than a
    # `verified` flag; recognise both so celebrity/brand profiles stay excluded.
    "badge", "official",
)


def _explicitly_verified(value: Any) -> bool:
    """Recognize explicit verification values from public Snapchat payloads."""
    if not isinstance(value, dict):
        return False
    return any(
        (flag is True)
        or (isinstance(flag, int) and not isinstance(flag, bool) and flag == 1)
        or (isinstance(flag, str) and flag.strip().lower() in {"true", "1", "yes"})
        for flag in (value.get(key) for key in _VERIFIED_FLAGS)
    )


def _decode_json_str(s: str) -> str:
    try:
        return json.loads(f'"{s}"')
    except Exception:
        return s


def _allowed_public_page(url: str) -> bool:
    parsed = urlparse(str(url))
    host = (parsed.hostname or "").lower().rstrip(".")
    return (
        parsed.scheme == "https"
        and host in {"snapchat.com", "www.snapchat.com", "story.snapchat.com"}
        and _PUBLIC_PATH_RE.fullmatch(parsed.path) is not None
    )


def _snapchat_add_profile_url(username: str | None) -> str | None:
    """Return the canonical public profile URL for a safe handle."""
    handle = str(username or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", handle):
        return None
    return f"https://www.snapchat.com/add/{handle}"


def _retry_after_seconds(value: Any, *, now: datetime | None = None) -> int | None:
    """Parse either Retry-After delta-seconds or its HTTP-date form."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        seconds = int(text)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        seconds = (retry_at - (now or datetime.now(timezone.utc))).total_seconds()
    if seconds <= 0:
        return 1
    return min(7 * 24 * 60 * 60, max(1, int(seconds)))


class _PublicPageHttpError(RuntimeError):
    def __init__(self, status_code: int, retry_after_seconds: int | None = None):
        self.status_code = int(status_code)
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"public_http_{self.status_code}")


def _scalar(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


def _to_timestamp(value: Any, *, milliseconds: bool = False) -> str | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
        if milliseconds or number > 10_000_000_000:
            number /= 1000
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _public_media_url(value: Any) -> str | None:
    if isinstance(value, str):
        # Discover payloads sometimes carry a doubled URL such as
        # "https://app.snapchat.comhttps://cf-st.sc-cdn.net/..."; keep the
        # innermost real URL instead of storing an unfetchable string.
        inner = value.rfind("https://")
        if inner > 0:
            value = value[inner:]
        parsed = urlparse(value)
        if parsed.scheme == "https" and parsed.hostname:
            return value[:4000]
    if isinstance(value, dict):
        for child in value.values():
            found = _public_media_url(child)
            if found:
                return found
    if isinstance(value, list):
        for child in value:
            found = _public_media_url(child)
            if found:
                return found
    return None


def _public_profile_handle(value: Any, fallback: str | None) -> str | None:
    if isinstance(value, dict) and "__ref" in value:
        return fallback
    if isinstance(value, dict):
        for key in ("username", "handle", "publicUsername", "displayName"):
            candidate = _scalar(value.get(key))
            if candidate:
                return candidate.lstrip("@")[:100]
    return fallback[:100] if fallback else None


def _make_public_snap_item(
    identity: str,
    story: dict[str, Any],
    metadata: dict[str, Any],
    *,
    surface: str,
    fallback_username: str | None,
    content_type: str,
    fallback_url: str,
) -> dict[str, Any] | None:
    provider_id = (
        _scalar(story.get("storyId"))
        or _scalar(story.get("id"))
        or _scalar(story.get("storyTapId"))
        or identity
    )
    if not provider_id:
        return None
    video = metadata.get("videoMetadata") if isinstance(metadata.get("videoMetadata"), dict) else {}
    snaps = story.get("snapList") or story.get("snaps") or []
    media_url = _public_media_url(video.get("contentUrl"))
    if not media_url:
        media_url = _public_media_url(snaps)
    thumbnail = _public_media_url(story.get("thumbnailUrl")) or _public_media_url(video.get("thumbnailUrl"))
    title = (
        _scalar(story.get("storyTitle"))
        or _scalar(story.get("title"))
        or _scalar(video.get("name"))
        or _scalar(metadata.get("llmTitle"))
        or _scalar(story.get("storySubtitle"))
    )
    creator = video.get("creator") or story.get("creator")
    if _explicitly_verified(creator):
        return None
    username = _public_profile_handle(creator, fallback_username)
    posted = (
        _to_timestamp(video.get("uploadDateMs"), milliseconds=True)
        or _to_timestamp(story.get("publishedTimeInSec"))
        or _to_timestamp(story.get("timestampInSec"))
    )
    if content_type == "public_story" and posted:
        parsed_posted = datetime.fromisoformat(posted)
        expires = (parsed_posted + timedelta(hours=24)).isoformat()
    else:
        expires = _to_timestamp(story.get("expiresAt"))

    canonical_suffix = _scalar(story.get("canonicalUrlSuffix"))
    if surface == "spotlight" and canonical_suffix:
        story_url = "https://www.snapchat.com/spotlight/" + quote(canonical_suffix.lstrip("/"), safe="/@-._~")
    else:
        story_url = fallback_url
    stable_id = hashlib.sha256(f"{surface}:{provider_id}".encode("utf-8")).hexdigest()[:40]
    item_metadata: dict[str, Any] = {
        "content_type": content_type,
        "surface": surface,
        "provider_id": provider_id[:200],
        "snap_count": len(snaps) if isinstance(snaps, list) else 0,
    }
    stats = metadata.get("engagementStats")
    if isinstance(stats, dict):
        for field in ("viewCount", "shareCount", "commentCount"):
            if isinstance(stats.get(field), (int, float)):
                item_metadata[field] = int(stats[field])
    return {
        "id": stable_id,
        "username": username,
        "title": title[:500] if title else None,
        "url": story_url,
        "media_url": media_url,
        "thumbnail_url": thumbnail,
        "posted_at": posted,
        "expires_at": expires,
        "metadata": item_metadata,
    }


_JSON_LD_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S,
)
_JSON_LD_KIND_RE = re.compile(r"^/@([A-Za-z0-9._-]{1,100})/(highlight|spotlight)/([A-Za-z0-9_-]{1,200})/?$")


def _extract_jsonld_snap_items(html: str, target_url: str, username: str | None) -> list[dict[str, Any]]:
    """Fallback for Snapchat's App-Router profile pages (live since ~2026-12-01).

    These pages no longer ship ``__NEXT_DATA__``; public Highlights and
    Spotlights are exposed only as schema.org ``VideoObject`` JSON-LD (a bare
    object per Spotlight, an ``ItemList`` for Highlights). Without this the
    extractor returned ``[]`` for every profile and both tables went silent.
    Only items whose URL is under the profile's own ``/@handle/`` are kept, and
    the caller's raw-HTML verified-badge guard still runs first.
    """
    handle = (username or "").lstrip("@").lower() or None
    items: dict[str, dict[str, Any]] = {}
    for match in _JSON_LD_RE.finditer(html or ""):
        try:
            block = json.loads(match.group(1))
        except (TypeError, ValueError):
            continue
        if not isinstance(block, dict):
            continue
        candidates = [block]
        elements = block.get("itemListElement")
        if isinstance(elements, list):
            candidates.extend(el for el in elements[:50] if isinstance(el, dict))
        for obj in candidates:
            if obj.get("@type") != "VideoObject":
                continue
            url = _scalar(obj.get("url"))
            parsed = urlparse(url or "")
            if parsed.scheme != "https" or (parsed.hostname or "").lower() not in {"snapchat.com", "www.snapchat.com"}:
                continue
            kind = _JSON_LD_KIND_RE.match(parsed.path or "")
            if not kind:
                continue
            owner, content_type, provider_id = kind.group(1), kind.group(2), kind.group(3)
            if handle and owner.lower() != handle:
                continue
            media_url = _public_media_url(obj.get("contentUrl"))
            thumbnail_url = _public_media_url(obj.get("thumbnailUrl"))
            # Some Spotlights publish only a thumbnail + embedUrl (no
            # contentUrl); keep them with media_url NULL rather than drop them.
            if not media_url and not thumbnail_url:
                continue
            posted_at = None
            upload = _scalar(obj.get("uploadDate"))
            if upload:
                try:
                    posted_at = datetime.fromisoformat(str(upload).replace("Z", "+00:00")).isoformat()
                except ValueError:
                    posted_at = None
            surface = f"profile_{content_type}"
            stable_id = hashlib.sha256(
                f"{surface}:{provider_id}:{provider_id}".encode("utf-8")
            ).hexdigest()[:40]
            title = _scalar(obj.get("name"))
            items[stable_id] = {
                "id": stable_id,
                "username": owner[:100],
                "title": title[:500] if title else None,
                "url": target_url,
                "media_url": media_url,
                "thumbnail_url": thumbnail_url,
                "posted_at": posted_at,
                "expires_at": None,
                "metadata": {
                    "content_type": content_type,
                    "surface": surface,
                    "provider_id": provider_id[:200],
                    "parent_id": provider_id[:200],
                    "item_url": url[:1000],
                    "embed_url": (_scalar(obj.get("embedUrl")) or "")[:1000] or None,
                    "encoding_format": _scalar(obj.get("encodingFormat")),
                    "source_format": "json_ld",
                },
            }
    return list(items.values())


_RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
_RSC_ITEM_START_RE = re.compile(r'\{"(?:tile|playback)":')
_APP_ROUTER_MAX_ITEMS_PER_TYPE = 25


def _rsc_payload(html: str) -> str:
    """Concatenate the App Router's ``self.__next_f.push([1, "..."])`` chunks."""
    parts: list[str] = []
    for match in _RSC_PUSH_RE.finditer(html or ""):
        try:
            parts.append(json.loads(f'"{match.group(1)}"'))
        except ValueError:
            continue
    return "".join(parts)


def _extract_rsc_snap_items(html: str, target_url: str, username: str | None) -> list[dict[str, Any]]:
    """Read profile Highlight/Spotlight tiles from the App Router RSC stream.

    The JSON-LD ``ItemList`` only lists *video* Highlights and is truncated;
    image-only Highlights (and most of a large Highlight shelf) exist solely
    in the RSC content panels as ``{"tile": {...}, "playback": {...}}``
    objects, where ``tile.href`` is ``/@handle/(highlight|spotlight)/<id>``.
    Ids are derived exactly like the JSON-LD path so both sources merge.
    """
    payload = _rsc_payload(html)
    if not payload:
        return []
    handle = (username or "").lstrip("@").lower() or None
    decoder = json.JSONDecoder()
    items: dict[str, dict[str, Any]] = {}
    for match in _RSC_ITEM_START_RE.finditer(payload):
        try:
            obj, _ = decoder.raw_decode(payload, match.start())
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        tile, playback = obj.get("tile"), obj.get("playback")
        if not isinstance(tile, dict) or not isinstance(playback, dict):
            continue
        href = _scalar(tile.get("href")) or ""
        kind = _JSON_LD_KIND_RE.match(urlparse(href).path or "") if href.startswith("/@") else None
        if not kind:
            continue
        owner, content_type, provider_id = kind.group(1), kind.group(2), kind.group(3)
        if handle and owner.lower() != handle:
            continue
        snaps: list[dict[str, Any]] = []
        sequence = playback.get("sequence")
        seq_items = sequence.get("items") if isinstance(sequence, dict) else None
        if isinstance(seq_items, list):
            for snap in seq_items[:25]:
                if not isinstance(snap, dict):
                    continue
                src = _public_media_url(snap.get("src"))
                if src:
                    snaps.append({
                        "kind": _scalar(snap.get("kind")),
                        "id": (_scalar(snap.get("id")) or "")[:200] or None,
                        "media_url": src,
                    })
        video = playback.get("video") if isinstance(playback.get("video"), dict) else {}
        media_url = snaps[0]["media_url"] if snaps else _public_media_url(video.get("videoUrl"))
        thumbnail_url = (
            _public_media_url(tile.get("thumbnailUrl"))
            or _public_media_url(video.get("posterUrl"))
        )
        if not media_url and not thumbnail_url:
            continue
        posted_at = _to_timestamp(
            obj.get("postedAtMs") or playback.get("dateMs") or video.get("uploadTimestampMs"),
            milliseconds=True,
        )
        surface = f"profile_{content_type}"
        stable_id = hashlib.sha256(
            f"{surface}:{provider_id}:{provider_id}".encode("utf-8")
        ).hexdigest()[:40]
        title = _scalar(tile.get("title")) or _scalar(playback.get("title"))
        metadata: dict[str, Any] = {
            "content_type": content_type,
            "surface": surface,
            "provider_id": provider_id[:200],
            "parent_id": provider_id[:200],
            "item_url": f"https://www.snapchat.com{urlparse(href).path}"[:1000],
            "source_format": "rsc",
        }
        if snaps:
            metadata["snap_count"] = len(snaps)
            metadata["snaps"] = snaps
        items.setdefault(stable_id, {
            "id": stable_id,
            "username": owner[:100],
            "title": title[:500] if title else None,
            "url": target_url,
            "media_url": media_url,
            "thumbnail_url": thumbnail_url,
            "posted_at": posted_at,
            "expires_at": None,
            "metadata": metadata,
        })
    return list(items.values())


def _extract_app_router_snap_items(html: str, target_url: str, username: str | None) -> list[dict[str, Any]]:
    """Merge JSON-LD and RSC tiles, bounded per content type.

    JSON-LD wins on fields it carries (it has the canonical video
    ``contentUrl``); RSC fills gaps and contributes the items JSON-LD omits.
    The cap is per content type so a long Spotlight shelf cannot starve
    Highlights (and vice versa).
    """
    merged: dict[str, dict[str, Any]] = {}
    for item in _extract_jsonld_snap_items(html, target_url, username):
        merged[item["id"]] = item
    for item in _extract_rsc_snap_items(html, target_url, username):
        existing = merged.get(item["id"])
        if existing is None:
            merged[item["id"]] = item
            continue
        for key, value in item.items():
            if key == "metadata":
                existing["metadata"] = {**value, **existing["metadata"]}
            elif existing.get(key) is None:
                existing[key] = value
    per_type: dict[str, int] = {}
    selected: list[dict[str, Any]] = []
    for item in merged.values():
        content_type = str(item["metadata"].get("content_type"))
        if per_type.get(content_type, 0) >= _APP_ROUTER_MAX_ITEMS_PER_TYPE:
            continue
        per_type[content_type] = per_type.get(content_type, 0) + 1
        selected.append(item)
    return selected


def _extract_public_snap_items(html: str, target_url: str, username: str | None) -> list[dict[str, Any]]:
    tag = BeautifulSoup(html, "html.parser").find("script", id="__NEXT_DATA__")
    if tag is None:
        match = _NEXT_DATA_RE.search(html)
        if not match:
            return _extract_app_router_snap_items(html, target_url, username)
        raw_json = match.group(1)
    else:
        raw_json = tag.string or tag.get_text()
    try:
        next_data = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(next_data, dict):
        return []
    props = next_data.get("props")
    page = props.get("pageProps", {}) if isinstance(props, dict) else {}
    if not isinstance(page, dict):
        return []
    items: dict[str, dict[str, Any]] = {}

    # story.snapchat.com/@<username> carries public profiles, active stories,
    # curated highlights, and Spotlight clips in the same __NEXT_DATA__ blob.
    # Normalize every public Snap separately so multi-Snap stories are not
    # collapsed to the first media URL.
    user_profile = page.get("userProfile") if isinstance(page.get("userProfile"), dict) else {}
    # Snapchat moved the public-profile block from a flat `publicProfileInfo` to a
    # discriminated union `{"$case": "<case>", "<case>": {...}}` (seen live
    # 2026-12: `{"$case": "userInfo", "userInfo": {...}}`). Accept both shapes so
    # username attribution and the verified-account exclusion keep working instead
    # of silently reading an empty dict (which disabled the verified guard).
    profile_info: dict[str, Any] = {}
    for key in ("publicProfileInfo", "userInfo", "publicProfile"):
        candidate = user_profile.get(key)
        if isinstance(candidate, dict):
            profile_info = candidate
            break
    case_key = user_profile.get("$case")
    if not profile_info and isinstance(case_key, str):
        candidate = user_profile.get(case_key)
        if isinstance(candidate, dict):
            profile_info = candidate
    if any(_explicitly_verified(obj) for obj in (user_profile, profile_info)):
        return []
    page_username = _public_profile_handle(profile_info, username)

    def add_snap_list(
        parent: Any,
        *,
        content_type: str,
        surface: str,
        parent_id: str | None = None,
        parent_title: str | None = None,
    ) -> None:
        if not isinstance(parent, dict):
            return
        snap_list = parent.get("snapList")
        if not isinstance(snap_list, list):
            return
        for index, snap in enumerate(snap_list[:25]):
            if not isinstance(snap, dict):
                continue
            snap_urls = snap.get("snapUrls") if isinstance(snap.get("snapUrls"), dict) else {}
            media_url = (
                _public_media_url(snap_urls.get("mediaUrl"))
                or _public_media_url(snap.get("contentUrl"))
            )
            if not media_url:
                continue
            provider_id = (
                _scalar(snap.get("snapId"))
                or _scalar(snap.get("id"))
                or media_url
            )
            timestamp_value = _scalar(snap.get("timestampInSec"))
            posted_at = _to_timestamp(timestamp_value)
            if content_type == "public_story" and posted_at:
                expires_at = (
                    datetime.fromisoformat(posted_at) + timedelta(hours=24)
                ).isoformat()
            else:
                expires_at = _to_timestamp(_scalar(snap.get("expiresAt")))
            title = (
                _scalar(snap.get("storyTitle"))
                or _scalar(snap.get("title"))
                or parent_title
            )
            thumb_urls = snap.get("snapUrls") if isinstance(snap.get("snapUrls"), dict) else {}
            thumbnail = (
                _public_media_url(thumb_urls.get("thumbnailUrl"))
                or _public_media_url(snap.get("thumbnailUrl"))
            )
            stable_id = hashlib.sha256(
                f"{surface}:{parent_id or ''}:{provider_id}".encode("utf-8")
            ).hexdigest()[:40]
            item = {
                "id": stable_id,
                "username": page_username,
                "title": title[:500] if title else None,
                "url": target_url,
                "media_url": media_url,
                "thumbnail_url": thumbnail,
                "posted_at": posted_at,
                "expires_at": expires_at,
                "metadata": {
                    "content_type": content_type,
                    "surface": surface,
                    "provider_id": str(provider_id)[:200],
                    "parent_id": str(parent_id)[:200] if parent_id else None,
                    "snap_media_type": _scalar(snap.get("snapMediaType")),
                    "snap_index": index,
                },
            }
            items[stable_id] = item

    story = page.get("story")
    add_snap_list(story, content_type="public_story", surface="profile_story")

    highlights = page.get("curatedHighlights", [])
    if isinstance(highlights, list):
        for highlight in highlights[:25]:
            if not isinstance(highlight, dict):
                continue
            add_snap_list(
                highlight,
                content_type="highlight",
                surface="profile_highlight",
                parent_id=_scalar(highlight.get("highlightId")),
                parent_title=_scalar(highlight.get("storyTitle")),
            )

    spotlights = page.get("spotlightHighlights", [])
    if isinstance(spotlights, list):
        for spotlight in spotlights[:25]:
            if not isinstance(spotlight, dict):
                continue
            add_snap_list(
                spotlight,
                content_type="spotlight",
                surface="profile_spotlight",
                parent_id=_scalar(spotlight.get("spotlightId") or spotlight.get("id")),
                parent_title=_scalar(spotlight.get("storyTitle") or spotlight.get("title")),
            )

    feed = page.get("spotlightFeed", {})
    spotlight = feed.get("spotlightStories", []) if isinstance(feed, dict) else []
    if isinstance(spotlight, list):
        for index, entry in enumerate(spotlight[:25]):
            if not isinstance(entry, dict):
                continue
            story = entry.get("story") if isinstance(entry.get("story"), dict) else {}
            metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
            item = _make_public_snap_item(
                str(index), story, metadata, surface="spotlight",
                fallback_username=username, content_type="spotlight", fallback_url=target_url,
            )
            if item:
                items[item["id"]] = item

    apollo = page.get("initialApollo", {})
    state = apollo.get("state", {}) if isinstance(apollo, dict) else {}
    if isinstance(state, dict):
        for entity_key, entity in list(state.items())[:2000]:
            if not isinstance(entity, dict) or entity.get("__typename") not in {"SnapProStory", "PremiumPublisherStory"}:
                continue
            raw_type = str(entity.get("type") or entity.get("storyType") or "").lower()
            if "highlight" in raw_type or entity.get("highlightId"):
                content_type = "highlight"
            elif "spotlight" in raw_type:
                content_type = "spotlight"
            else:
                content_type = "public_story"
            story = dict(entity)
            for creator_key in ("creator", "publisher", "profile"):
                creator = story.get(creator_key)
                if isinstance(creator, dict) and creator.get("__ref"):
                    story[creator_key] = state.get(str(creator["__ref"]), creator)
            snaps = story.get("snaps")
            if isinstance(snaps, list):
                story["snapList"] = [
                    state.get(str(ref.get("__ref")), ref) if isinstance(ref, dict) else ref
                    for ref in snaps[:25]
                ]
            item = _make_public_snap_item(
                str(entity_key), story, {}, surface="discover",
                fallback_username=username, content_type=content_type, fallback_url=target_url,
            )
            if item:
                items[item["id"]] = item
    # Keep the response bounded without letting a profile's active story list
    # starve its Highlights or Spotlight items. Preserve source order within
    # each content type and select one item per type per pass.
    by_content_type: dict[str, list[dict[str, Any]]] = {}
    for item in items.values():
        content_type = str(item.get("metadata", {}).get("content_type") or "unknown")
        by_content_type.setdefault(content_type, []).append(item)
    selected: list[dict[str, Any]] = []
    offsets = {content_type: 0 for content_type in by_content_type}
    while len(selected) < 25:
        added = False
        for content_type, candidates in by_content_type.items():
            offset = offsets[content_type]
            if offset >= len(candidates):
                continue
            selected.append(candidates[offset])
            offsets[content_type] = offset + 1
            added = True
            if len(selected) >= 25:
                break
        if not added:
            break
    return selected


_SNAP_MEDIA_HOST_SUFFIXES = (".sc-cdn.net", ".snapchat.com")
_SNAP_MEDIA_MAX_BYTES = 200 * 1024 * 1024
_SNAP_MEDIA_TABLES = (
    ("snapchat_stories", "story_id", "story"),
    ("snapchat_spotlights", "spotlight_id", "spotlight"),
    ("snapchat_highlights", "highlight_id", "highlight"),
)


def _snap_media_url_allowed(url: str | None) -> bool:
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(host.endswith(sfx) for sfx in _SNAP_MEDIA_HOST_SUFFIXES)


def _sniff_snap_media(data: bytes) -> tuple[str, str] | None:
    """(content_type, extension) from magic bytes; None if not image/video."""
    head = data[:16]
    if head[4:8] == b"ftyp":
        return "video", "mp4"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "video", "webm"
    if head[:3] == b"\xff\xd8\xff":
        return "photo", "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "photo", "png"
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "photo", "webp"
    return None


class SnapchatCollector(ProfileOnlyCollector):
    SOURCE_NAME = "snapchat"
    PROFILE_TABLE = "snapchat_profiles"
    _last_seed_at = 0.0

    async def _collect_authenticated_feeds(self) -> int:
        """Seed Discover and Spotlight from the existing Chrome session only."""
        if self.pool is None:
            return 0
        from src.core.extractor_fallback import _snapshot_cookies, filter_vault_cookies
        from pathlib import Path

        cookies = filter_vault_cookies(
            "snapchat",
            _snapshot_cookies(Path(os.getenv("BROWSER_COOKIE_VAULT_DIR", "credentials/browser_cookies")), "snapchat"),
        )
        if not cookies:
            return 0

        def fetch() -> list[tuple[str, list[dict[str, Any]]]]:
            session = httpx.Client(timeout=(5, 20), follow_redirects=True)
            for cookie in cookies:
                session.cookies.set(str(cookie["name"]), str(cookie["value"]), domain=str(cookie.get("domain") or ".snapchat.com"), path=str(cookie.get("path") or "/"))
            try:
                output = []
                for surface, url in (("discover", "https://www.snapchat.com/discover"), ("spotlight", "https://www.snapchat.com/spotlight")):
                    response = session.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
                    if response.status_code >= 400 or "/login" in str(response.url).lower():
                        raise RuntimeError("feed_auth_required")
                    output.append((surface, _extract_public_snap_items(response.text, str(response.url), None)))
                return output
            finally:
                session.close()

        feeds = await asyncio.to_thread(fetch)
        stored = 0
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for surface, items in feeds:
                    for item in items:
                        content_type = str(item.get("metadata", {}).get("content_type") or "public_story")
                        table_name, id_column = _snapchat_storage_target(content_type)
                        status = await conn.execute(
                            f"""INSERT INTO {table_name}
                                  ({id_column},username,title,story_url,media_url,thumbnail_url,posted_at,expires_at,collected_at,metadata)
                                VALUES ($1,$2,$3,$4,$5,$6,$7::text::timestamptz,$8::text::timestamptz,NOW(),$9::jsonb)
                                ON CONFLICT ({id_column}) DO UPDATE SET
                                  title=COALESCE(EXCLUDED.title,{table_name}.title),
                                  story_url=EXCLUDED.story_url,media_url=COALESCE(EXCLUDED.media_url,{table_name}.media_url),
                                  thumbnail_url=COALESCE(EXCLUDED.thumbnail_url,{table_name}.thumbnail_url),collected_at=NOW(),
                                  metadata={table_name}.metadata||EXCLUDED.metadata""",
                            item["id"], item["username"], item["title"], item["url"], item["media_url"], item["thumbnail_url"],
                            item["posted_at"], item["expires_at"], json.dumps({**item["metadata"], "collector": "authenticated_feed", "surface": surface}),
                        )
                        stored += int(status.endswith(" 1"))
                    await conn.execute(
                        """INSERT INTO collector_feed_cursors (source,surface,cursor,checked_at)
                           VALUES ('snapchat',$1,$2,NOW())
                           ON CONFLICT (source,surface) DO UPDATE SET cursor=EXCLUDED.cursor,checked_at=NOW()""",
                        surface, items[-1]["id"] if items else None,
                    )
        self.record_upstream_check()
        self._progress_count += stored
        return stored

    async def probe_profile(self, username: str) -> ProfileResult:
        url = f"https://snapchat.com/add/{username}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        }
        try:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                r = await client.get(url, headers=headers, timeout=10.0)
        except Exception as exc:
            return ProfileResult(exists=False, username=username, fields={}, error=f"http:{type(exc).__name__}")

        if r.status_code == 404:
            return ProfileResult(exists=False, username=username, fields={})
        if r.status_code >= 400:
            return ProfileResult(exists=False, username=username, fields={},
                                 error=f"http:{r.status_code}")

        html = r.text
        if self._page_has_explicit_verified_badge(html):
            return ProfileResult(
                exists=True, username=username, fields={}, excluded_verified=True,
            )
        display_name_m = _DISPLAY_NAME_RE.search(html)
        bitmoji_m = _BITMOJI_URL_RE.search(html)
        snap_score_m = _SNAP_SCORE_RE.search(html)

        bitmoji_url = _decode_json_str(bitmoji_m.group(1)) if bitmoji_m else None
        bitmoji_version: Optional[int] = None
        if bitmoji_url:
            v = _BITMOJI_VER_RE.search(bitmoji_url)
            if v:
                try:
                    bitmoji_version = int(v.group(1))
                except ValueError:
                    bitmoji_version = None

        # Empty display name + no bitmoji + no snap_score = probably a page
        # that redirected but has no real profile. Treat as not_found.
        if not display_name_m and not bitmoji_url and not snap_score_m:
            return ProfileResult(exists=False, username=username, fields={})

        return ProfileResult(
            exists=True,
            username=username,
            fields={
                "display_name": _decode_json_str(display_name_m.group(1)) if display_name_m else None,
                "bitmoji_url": bitmoji_url,
                "bitmoji_version": bitmoji_version,
                "snap_score": int(snap_score_m.group(1)) if snap_score_m else None,
            },
        )

    @staticmethod
    def _fetch_public_page(target_url: str) -> str:
        if not _allowed_public_page(target_url):
            raise ValueError("unsupported_public_page")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
        try:
            with httpx.Client(timeout=(5, 20), follow_redirects=False) as session:
                current_url = target_url
                for redirect_count in range(_MAX_PUBLIC_REDIRECTS + 1):
                    with session.stream(
                        "GET",
                        current_url,
                        headers=headers,
                    ) as response:
                        if response.status_code in _REDIRECT_STATUSES:
                            if redirect_count >= _MAX_PUBLIC_REDIRECTS:
                                raise RuntimeError("public_redirect_limit")
                            location = response.headers.get("Location")
                            if not location:
                                raise RuntimeError("public_redirect_missing_location")
                            next_url = urljoin(current_url, location)
                            if not _allowed_public_page(next_url):
                                raise RuntimeError("public_redirect_rejected")
                            current_url = next_url
                            continue
                        if response.status_code >= 400:
                            raise _PublicPageHttpError(
                                response.status_code,
                                _retry_after_seconds(response.headers.get("Retry-After")),
                            )
                        if not _allowed_public_page(getattr(response, "url", None) or current_url):
                            raise RuntimeError("public_redirect_rejected")
                        chunks = bytearray()
                        for chunk in response.iter_bytes(chunk_size=64 * 1024):
                            if not chunk:
                                continue
                            chunks.extend(chunk)
                            if len(chunks) > 5 * 1024 * 1024:
                                raise RuntimeError("public_page_too_large")
                        return bytes(chunks).decode(response.encoding or "utf-8", "replace")
                raise RuntimeError("public_redirect_limit")
        except httpx.TimeoutException as exc:
            raise RuntimeError("public_request_timeout") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError("public_request_failed") from exc

    async def _download_pending_snap_media(self) -> int:
        """Archive story/spotlight/highlight media into the vault.

        The collector stored media URLs but never downloaded anything:
        media_items had 0 snapchat rows ever. Bounded per cycle; newest first
        (story URLs are short-lived); per-row status in ``metadata`` so dead
        URLs go terminal after 3 attempts; verified profiles are skipped.
        """
        if os.getenv("SNAPCHAT_MEDIA_ENABLED", "1").strip().lower() not in {"1", "true", "yes", "on"}:
            return 0
        if self.pool is None:
            return 0
        try:
            batch = max(1, min(50, int(os.getenv("SNAPCHAT_MEDIA_BATCH", "8"))))
        except (TypeError, ValueError):
            batch = 8
        union = " UNION ALL ".join(
            f"""SELECT '{table}' AS tbl, t.{id_col}::text AS item_id, '{kind}' AS kind,
                       t.username, COALESCE(t.media_url, t.thumbnail_url) AS url,
                       t.story_url, t.collected_at, t.metadata
                  FROM {table} t
                 WHERE {"COALESCE(t.media_url, t.thumbnail_url)" if kind == "spotlight" else "t.media_url"} IS NOT NULL
                   AND COALESCE(t.metadata->>'media_download_status', '') NOT IN ('done', 'terminal')
                   AND COALESCE(NULLIF(t.metadata->>'media_download_attempts', '')::int, 0) < 3"""
            for table, id_col, kind in _SNAP_MEDIA_TABLES
        )
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT c.* FROM ({union}) c
                 WHERE NOT EXISTS (
                        SELECT 1 FROM media_items m
                         WHERE m.source = 'snapchat' AND m.content_id = c.kind || '_' || c.item_id)
                   AND NOT EXISTS (
                        SELECT 1 FROM snapchat_profiles p
                         WHERE LOWER(p.username) = LOWER(c.username)
                           AND (LOWER(COALESCE(p.raw_payload->>'verified', '')) IN ('true', '1')
                                OR LOWER(COALESCE(p.raw_payload->>'excluded_verified', '')) IN ('true', '1')
                                OR LOWER(COALESCE(p.raw_payload->>'official', '')) IN ('true', '1')
                                OR COALESCE(p.raw_payload->>'badge', '') = '1'))
                 ORDER BY c.collected_at DESC NULLS LAST
                 LIMIT $1
                """,
                batch,
            )
        stored = 0
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Referer": "https://www.snapchat.com/",
        }
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
            for row in rows:
                table, item_id, kind = row["tbl"], row["item_id"], row["kind"]
                id_col = next(c for t, c, _ in _SNAP_MEDIA_TABLES if t == table)
                content_id = f"{kind}_{item_id}"
                raw_meta = row["metadata"]
                if isinstance(raw_meta, str):
                    try:
                        raw_meta = json.loads(raw_meta)
                    except ValueError:
                        raw_meta = {}
                attempts = int((raw_meta or {}).get("media_download_attempts") or 0) + 1
                url = row["url"]
                status, error = "retry", None
                try:
                    if not _snap_media_url_allowed(url):
                        raise ValueError("disallowed_media_url")
                    resp = await client.get(url, headers=headers)
                    if resp.status_code in (403, 404, 410):
                        status, error = "terminal", f"http_{resp.status_code}"
                    elif resp.status_code != 200:
                        error = f"http_{resp.status_code}"
                    elif len(resp.content) > _SNAP_MEDIA_MAX_BYTES:
                        status, error = "terminal", "too_large"
                    else:
                        sniffed = _sniff_snap_media(resp.content)
                        if sniffed is None:
                            status, error = "terminal", "invalid_media"
                        else:
                            ctype, ext = sniffed
                            username = (row["username"] or "snapchat").lstrip("@")
                            filename = self.build_filename(username, username, ctype, content_id, extension=ext)
                            meta = {
                                "snapchat_kind": kind, "item_id": item_id, "username": username,
                                "request_url": url, "story_url": row["story_url"],
                                "rebuild_target_tables": ["media_items", table],
                            }
                            artifact = write_atomic_artifact(
                                source=self.SOURCE_NAME, artifact_id=content_id,
                                artifact_kind="media_blob", data=resp.content, extension=ext,
                                metadata={**meta, "filename": filename, "source_url": row["story_url"] or url},
                                root=VAULT_ROOT,
                            )
                            if not artifact.path:
                                raise RuntimeError(artifact.error or "vault_artifact_write_failed")
                            await self.insert_media_item(
                                entity_id=username, entity_name=username, content_type=ctype,
                                content_id=content_id, filename=filename, file_path=str(artifact.path),
                                file_size=artifact.file_size, sha256=artifact.sha256,
                                source_url=row["story_url"] or url, metadata=meta,
                                kind="story" if kind == "story" else "post",
                                collection_surface="native",
                            )
                            status = "done"
                            stored += 1
                except Exception as exc:
                    error = str(exc)[:200] if isinstance(exc, ValueError) else type(exc).__name__.lower()
                    if isinstance(exc, ValueError):
                        status = "terminal"
                if status == "retry" and attempts >= 3:
                    status = "terminal"
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        f"UPDATE {table} SET metadata = COALESCE(metadata, '{{}}'::jsonb) || $2::jsonb "
                        f"WHERE {id_col}::text = $1",
                        item_id,
                        json.dumps({"media_download_status": status,
                                    "media_download_attempts": attempts,
                                    "media_download_last_error": error}),
                    )
        if stored:
            logger.info("snapchat: archived %d media item(s)", stored)
        return stored

    @staticmethod
    def _native_int_env(name: str, default: int) -> int:
        try:
            return max(0, int(os.getenv(name, str(default))))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _native_float_env(name: str, default: float) -> float:
        try:
            return max(0.0, float(os.getenv(name, str(default))))
        except (TypeError, ValueError):
            return default

    async def run_native_cycle(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"processed": 0, "items": 0}
        if os.getenv("SNAPCHAT_NATIVE_ENABLED", "1").strip().lower() not in {"1", "true", "yes", "on"}:
            summary["skipped"] = "disabled"
            return summary
        if self.pool is None:
            summary["skipped"] = "no_pool"
            return summary

        try:
            summary["media_stored"] = await self._download_pending_snap_media()
        except Exception as exc:
            logger.warning("Snapchat media download pass failed: %s", type(exc).__name__)

        try:
            summary["feed_items"] = await self._collect_authenticated_feeds()
        except Exception as exc:
            summary["feed_error"] = type(exc).__name__.lower()
            logger.warning("Snapchat authenticated feeds deferred: %s", summary["feed_error"])

        now_mono = time.monotonic()
        if now_mono - float(getattr(self, "_last_seed_at", 0.0) or 0.0) >= 900:
            await seed_native_targets(self.pool, self.SOURCE_NAME)
            self._last_seed_at = now_mono
            summary["seeded"] = 1

        cooldown_state = await get_dynamic_cooldown(
            self.pool,
            source="snapchat",
            scope="snapchat_public",
        )
        if cooldown_state and cooldown_state.active:
            summary["skipped"] = "snapchat_public_cooldown"
            return summary

        per_cycle = self._native_int_env("SNAPCHAT_NATIVE_PROFILES_PER_CYCLE", 12)
        delay_min = self._native_float_env("SNAPCHAT_NATIVE_PROFILE_DELAY_MIN", 2.0)
        delay_max = self._native_float_env("SNAPCHAT_NATIVE_PROFILE_DELAY_MAX", 4.0)
        if delay_max < delay_min:
            delay_max = delay_min
        timeout_streak = 0
        for index in range(per_cycle):
            if self._stop.is_set():
                break
            target = await claim_native_target(self.pool, self.SOURCE_NAME)
            if target is None:
                break
            summary["processed"] += 1
            target_url = str(target["target_url"])
            username = str(target["username"]) if target.get("username") else None
            stop_cycle = False
            try:
                target_url, items = await self._scrape_public_items(target_url, username)
                async with self.pool.acquire() as conn:
                    async with conn.transaction():
                        for item in items:
                            content_type = str(item.get("metadata", {}).get("content_type") or "public_story")
                            table_name, id_column = _snapchat_storage_target(content_type)
                            await conn.execute(
                                f"""
                                INSERT INTO {table_name}
                                    ({id_column},username,title,story_url,media_url,thumbnail_url,
                                     posted_at,expires_at,collected_at,metadata)
                                VALUES ($1,$2,$3,$4,$5,$6,$7::text::timestamptz,$8::text::timestamptz,now(),$9::jsonb)
                                ON CONFLICT ({id_column}) DO UPDATE SET
                                    username=COALESCE(EXCLUDED.username,{table_name}.username),
                                    title=COALESCE(EXCLUDED.title,{table_name}.title),
                                    story_url=EXCLUDED.story_url,
                                    media_url=COALESCE(EXCLUDED.media_url,{table_name}.media_url),
                                    thumbnail_url=COALESCE(EXCLUDED.thumbnail_url,{table_name}.thumbnail_url),
                                    posted_at=COALESCE(EXCLUDED.posted_at,{table_name}.posted_at),
                                    expires_at=COALESCE(EXCLUDED.expires_at,{table_name}.expires_at),
                                    collected_at=now(),metadata={table_name}.metadata||EXCLUDED.metadata
                                """,
                                item["id"], item["username"], item["title"], item["url"],
                                item["media_url"], item["thumbnail_url"], item["posted_at"],
                                item["expires_at"], json.dumps(item["metadata"]),
                            )
                await finish_native_target(
                    self.pool, self.SOURCE_NAME, int(target["id"]),
                    claim_token=target["claim_token"], success=True,
                )
                summary["items"] += len(items)
                timeout_streak = 0
            except Exception as exc:
                if str(exc) == "verified_account_excluded":
                    await finish_native_target(
                        self.pool, self.SOURCE_NAME, int(target["id"]),
                        claim_token=target["claim_token"], success=True,
                    )
                    summary["excluded_verified"] = summary.get("excluded_verified", 0) + 1
                    timeout_streak = 0
                else:
                    attempts = int(target.get("attempts") or 1)
                    exponential_retry = min(24 * 60 * 60, 15 * 60 * (2 ** min(max(attempts - 1, 0), 6)))
                    retry_after_seconds = getattr(exc, "retry_after_seconds", None)
                    if isinstance(exc, _PublicPageHttpError) and exc.status_code == 429:
                        retry_after_seconds = max(
                            exponential_retry,
                            int(retry_after_seconds or 0),
                        )
                        state = await record_dynamic_cooldown(
                            self.pool,
                            source="snapchat",
                            scope="snapchat_public",
                            base_seconds=max(60, int(retry_after_seconds or 0)),
                        )
                        logger.warning(
                            "Snapchat public 429: global cooldown for %ds (streak=%d)",
                            state.seconds_remaining,
                            state.streak,
                        )
                        stop_cycle = True
                    elif retry_after_seconds is None:
                        retry_after_seconds = max(exponential_retry, 2 * 60 * 60)
                    error = str(exc) if str(exc).startswith("public_") else type(exc).__name__.lower()
                    await finish_native_target(
                        self.pool, self.SOURCE_NAME, int(target["id"]),
                        claim_token=target["claim_token"], success=False,
                        error=error,
                        retry_after_seconds=retry_after_seconds,
                    )
                    logger.warning("Snapchat public scrape failed: %s", error)
                    summary["error"] = error
                    if error == "public_request_timeout":
                        timeout_streak += 1
                        summary["timeout_streak"] = timeout_streak
                        if timeout_streak >= 3:
                            stop_cycle = True
                    else:
                        timeout_streak = 0
            if stop_cycle or self._stop.is_set():
                break
            if index + 1 < per_cycle and delay_max > 0:
                await asyncio.sleep(random.uniform(delay_min, delay_max))
        return summary

    async def _scrape_public_items(
        self, target_url: str, username: str | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Try the story page, then Snapchat's public /add profile page.

        Some followed accounts publish Highlights on their public profile page
        even when the story URL returns 404 or has no story payload. The second
        request is limited to that public profile URL and is only made when the
        primary page is missing/empty; 403/429 and other request errors retain
        their existing backoff behavior.
        """
        fallback_url = _snapchat_add_profile_url(username)
        urls = [target_url]
        if fallback_url and fallback_url != target_url:
            urls.append(fallback_url)

        for index, url in enumerate(urls):
            try:
                html = await asyncio.to_thread(self._fetch_public_page, url)
            except _PublicPageHttpError as exc:
                if exc.status_code == 404 and index + 1 < len(urls):
                    continue
                raise

            if self._page_has_explicit_verified_badge(html):
                raise RuntimeError("verified_account_excluded")
            items = _extract_public_snap_items(html, url, username)
            if items:
                return url, items
            if index + 1 < len(urls):
                continue
            if index + 1 == len(urls):
                return url, []

        return target_url, []


__all__ = ["SnapchatCollector"]
