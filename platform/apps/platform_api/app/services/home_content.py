from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
import json
import logging
from pathlib import Path
import re
from secrets import token_urlsafe
from typing import Any
from urllib.parse import quote, unquote, urlparse
from xml.etree import ElementTree

import httpx

from python_packages.platform_domain.deadlock.constants import POOL_LIST, RANKS
from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.redis import redis_client


STEAM_NEWS_URL = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
DEADLOCK_APP_ID = 1422450
YOUTUBE_CHANNEL_ID = "UCNoxEIMEAbGHLpn2IGKqlCQ"
YOUTUBE_FEED_URL = (
    "https://www.youtube.com/feeds/videos.xml?channel_id=" + YOUTUBE_CHANNEL_ID
)
YOUTUBE_VIDEOS_URL = "https://www.youtube.com/@deadlockOldSparky/videos"
DEADLOCK_HERO_INDEX_URL = "https://deadlock.io/api/v1/heroes.json"
DEADLOCK_ITEM_INDEX_URL = "https://deadlock.io/api/v1/items.json"
DEADLOCK_ASSET_HERO_INDEX_URL = "https://api.deadlock-api.com/v1/assets/heroes"
DEADLOCK_ASSET_ITEM_INDEX_URL = "https://api.deadlock-api.com/v1/assets/items"
DEADLOCK_RANK_INDEX_URL = "https://api.deadlock-api.com/v1/assets/ranks"
DEADLOCK_ICON_INDEX_URL = "https://api.deadlock-api.com/v1/assets/icons"
DEADLOCK_ASSET_BASE_URL = "https://deadlock.io"
HOME_CONTENT_KEY = "platform:home-content:v4"
HOME_CONTENT_STALE_KEY = "platform:home-content:stale:v4"
HOME_CONTENT_LOCK_KEY = "platform:home-content:refresh-lock:v4"
PATCH_DETAIL_KEY_PREFIX = "platform:home-content:patch:v21:"
PATCH_DETAIL_MIGRATION_SOURCE_PREFIX = "platform:home-content:patch:v20:"
PATCH_ASSET_CATALOG_KEY = "platform:home-content:patch-assets:v9"
PATCH_ASSET_CATALOG_STALE_KEY = "platform:home-content:patch-assets-stale:v3"
PATCH_ASSET_PENDING_RETRY_KEY = "platform:home-content:patch-assets-pending-retry:v1"
PATCH_SITEMAP_INDEX_KEY = "platform:seo:patch-index:v1"
PATCH_DETAIL_TTL_SECONDS = 30 * 24 * 60 * 60
PATCH_ASSET_CATALOG_TTL_SECONDS = 6 * 60 * 60
PATCH_ASSET_CATALOG_STALE_TTL_SECONDS = 30 * 24 * 60 * 60
PATCH_ASSET_PENDING_RETRY_SECONDS = 5 * 60
HERO_IMAGE_CANDIDATES_VERSION = 1
ABILITY_STAT_CONTRACT_VERSION = 1
MAX_HERO_IMAGE_CANDIDATES = 4
REFRESH_LOCK_SECONDS = 30
HOME_PATCH_LIMIT = 4
HOME_VIDEO_LIMIT = 4
STEAM_NEWS_RESPONSE_MAX_BYTES = 8 * 1024 * 1024
SOURCE_DATE_MAX_FUTURE_SKEW = timedelta(days=1)
STEAM_NEWS_HOST_SUFFIXES = (
    "steampowered.com",
    "steamcommunity.com",
    "steamstatic.com",
    "akamaihd.net",
)
YOUTUBE_IMAGE_HOSTS = ("i2.ytimg.com", "i3.ytimg.com")
DEADLOCK_API_ASSET_HOST_SUFFIXES = ("assets-bucket.deadlock-api.com",)
OBJECTIVE_DEFINITIONS: dict[str, dict[str, Any]] = {
    "urn": {
        "title": "Urn",
        "icon_key": "soul_jar_marker_psd.png",
        "aliases": (
            "spirit urn",
            "the urn runner",
            "urn runner",
            "urn running",
            "the urn",
            "urn",
        ),
    },
    "unstable_rift": {
        "title": "Unstable Rift",
        "icon_key": "minimap_icon_koth.png",
        "aliases": (
            "the unstable rift",
            "unstable rift zone",
            "unstable rift",
            "rift troopers",
            "rift trooper",
            "king of the hill objective",
            "king of the hill",
        ),
    },
    "mid_boss": {
        "title": "Mid Boss",
        "icon_key": "boss_marker_neutral_psd.png",
        "aliases": ("mid boss", "mid-boss", "midboss"),
    },
}
OBJECTIVE_PREFIX_ALIASES = tuple(
    sorted(
        (
            (alias, objective_key)
            for objective_key, definition in OBJECTIVE_DEFINITIONS.items()
            for alias in definition["aliases"]
        ),
        key=lambda value: len(value[0]),
        reverse=True,
    )
)
PATCH_SCOPE_HEADINGS = {
    "urn / king of the hill": "objective",
    "objectives": "objective",
    "mid boss": "objective",
    "mid-boss": "objective",
    "general": "general",
    "items": "items",
    "heroes": "heroes",
}
PATCH_MODE_HEADINGS = {"street brawl": "Street Brawl"}
logger = logging.getLogger(__name__)
STEAM_CLAN_IMAGE_RE = re.compile(
    r"\{STEAM_CLAN(?:_LOC)?_IMAGE\}/(?P<clan_id>\d+)/(?P<asset>[a-fA-F0-9]{32,64}\.(?:avif|gif|jpe?g|png|webp))",
    re.IGNORECASE,
)
STEAM_CLAN_IMAGE_BASE_URL = "https://clan.fastly.steamstatic.com/images"
LOCK_RELEASE_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            source = next((value for name, value in attrs if name == "src" and value), None)
            if source and (
                STEAM_CLAN_IMAGE_RE.fullmatch(source)
                or source.startswith(f"{STEAM_CLAN_IMAGE_BASE_URL}/")
            ):
                self.parts.append(f"\n{source}\n")
        if tag in {"br", "p", "li", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")


def _plain_text(value: str, *, max_length: int) -> str:
    # Steam News commonly returns BBCode (including inline scope labels such
    # as ``[b]Heroes:[/b]``) rather than HTML. Normalize its structural tags
    # before HTML extraction so headings do not become part of the preceding
    # change and disappear from the patch parser's section state.
    value = _normalize_steam_bbcode(value.replace("\\-", "-"))
    extractor = _TextExtractor()
    extractor.feed(unescape(value))
    lines = [" ".join(line.split()) for line in "".join(extractor.parts).splitlines()]
    normalized = "\n".join(
        line
        for line in lines
        if line and not _STEAM_DECORATIVE_SEPARATOR_LINE_RE.fullmatch(line)
    ).strip()
    normalized = re.sub(
        r"\{STEAM_CLAN(?:_LOC)?_IMAGE\}/(\d+)/([a-f0-9]{32,64}\.(?:avif|gif|jpe?g|png|webp))",
        lambda match: f"{STEAM_CLAN_IMAGE_BASE_URL}/{match.group(1)}/{match.group(2)}",
        normalized,
        flags=re.IGNORECASE,
    )
    return normalized[:max_length]


def _extract_patch_change_group_sources(value: str) -> list[dict[str, Any]]:
    """Keep explicit bold-heading/list relationships before Steam markup is flattened."""
    patterns = (
        re.compile(
            r"\[b\](?P<heading>(?:(?!\[/b\]).)*)\[/b\](?:\s|\[/?p\])*\[list(?:=[^\]]*)?\](?P<items>.*?)\[/list\]",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"<(?:b|strong)\b[^>]*>(?P<heading>(?:(?!</(?:b|strong)>).)*)</(?:b|strong)>(?:\s|</?p\b[^>]*>)*<(?:ul|ol)\b[^>]*>(?P<items>.*?)</(?:ul|ol)>",
            re.IGNORECASE | re.DOTALL,
        ),
    )
    item_patterns = (
        re.compile(r"\[\*\](?P<item>.*?)(?=\[\*\]|\[/list\]|$)", re.IGNORECASE | re.DOTALL),
        re.compile(r"<li\b[^>]*>(?P<item>.*?)</li>", re.IGNORECASE | re.DOTALL),
    )
    groups: list[dict[str, Any]] = []
    for block_pattern in patterns:
        for block in block_pattern.finditer(value):
            heading = _plain_text(block.group("heading"), max_length=120)
            items_source = block.group("items")
            item_pattern = item_patterns[0] if block_pattern is patterns[0] else item_patterns[1]
            items = [
                _plain_text(match.group("item"), max_length=10000)
                for match in item_pattern.finditer(items_source)
            ]
            items = [item for item in items if item]
            group = {"heading": heading, "items": items}
            if heading and items and group not in groups:
                groups.append(group)
    return groups


def _extract_patch_heading_sources(value: str) -> list[str]:
    """Retain standalone Steam headings before block markup is flattened."""
    value = _steam_article_breaks(value)
    patterns = (
        re.compile(r"\[h[1-6]\](?P<heading>.*?)\[/h[1-6]\]", re.IGNORECASE | re.DOTALL),
        re.compile(r"<h[1-6]\b[^>]*>(?P<heading>.*?)</h[1-6]>", re.IGNORECASE | re.DOTALL),
        re.compile(
            r"(?:^|[\r\n]|\[/?p[ \t]*\])[ \t]*\[b\]"
            r"(?P<heading>(?:(?!\[/?(?:b|p)[ \t]*\])[^\r\n])+)\[/b\]"
            r"(?=[ \t]*(?:$|[\r\n]|\[/?p[ \t]*\]))",
            re.IGNORECASE,
        ),
        re.compile(
            r"<p\b[^>]*>\s*<(?:b|strong)\b[^>]*>(?P<heading>.*?)</(?:b|strong)>\s*</p>",
            re.IGNORECASE | re.DOTALL,
        ),
    )
    heading_positions: dict[str, int] = {}
    grouped_headings = {
        str(group.get("heading") or "").strip().casefold()
        for group in _extract_patch_change_group_sources(value)
    }
    listed_items = {
        item.strip().casefold()
        for descriptor in _extract_patch_list_sources(value)
        for item in descriptor.get("items", [])
        if isinstance(item, str)
    }
    for pattern in patterns:
        for match in pattern.finditer(value):
            heading = _plain_text(match.group("heading"), max_length=120)
            if not heading or heading.casefold() in grouped_headings or heading.casefold() in listed_items:
                continue
            heading_positions.setdefault(heading, match.start())
    return sorted(heading_positions, key=heading_positions.__getitem__)


def _extract_patch_list_sources(value: str) -> list[dict[str, Any]]:
    """Extract ordered and unordered Steam lists before text normalization."""
    patterns = (
        (re.compile(r"\[olist(?:=[^\]]*)?\](?P<items>.*?)\[/olist\]", re.I | re.S), True, "bbcode"),
        (re.compile(r"\[list(?:=[^\]]*)?\](?P<items>.*?)\[/list\]", re.I | re.S), False, "bbcode"),
        (re.compile(r"<ol\b[^>]*>(?P<items>.*?)</ol>", re.I | re.S), True, "html"),
        (re.compile(r"<ul\b[^>]*>(?P<items>.*?)</ul>", re.I | re.S), False, "html"),
    )
    matches: list[tuple[int, dict[str, Any]]] = []
    for pattern, ordered, kind in patterns:
        item_pattern = (
            re.compile(r"\[\*\](?P<item>.*?)(?=\[\*\]|\[/list\]|\[/olist\]|$)", re.I | re.S)
            if kind == "bbcode"
            else re.compile(r"<li\b[^>]*>(?P<item>.*?)</li>", re.I | re.S)
        )
        for block in pattern.finditer(value):
            items = [
                _plain_text(match.group("item"), max_length=10000)
                for match in item_pattern.finditer(block.group("items"))
            ]
            items = [item for item in items if item]
            descriptor = {"items": items, "ordered": ordered}
            if items and descriptor not in [item for _position, item in matches]:
                matches.append((block.start(), descriptor))
    return [descriptor for _position, descriptor in sorted(matches)]


_STEAM_BBCODE_SCOPE_RE = re.compile(
    r"\[b\]\s*(?P<scope>general|items|heroes|objectives)\s*:?\s*\[/b\]",
    re.IGNORECASE,
)
_STEAM_BBCODE_BLOCK_RE = re.compile(
    r"\[/?(?:p|h[1-6]|list|olist|ul|ol)\s*\]",
    re.IGNORECASE,
)
_STEAM_BBCODE_IMAGE_RE = re.compile(
    r"\[img(?:\s+src\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\]\s]+))?\s*\]"
    r".*?\[/img\]"
    r"(?P<lead>[ \t]*\[b\](?P<title>[^\[\]\r\n]{1,120})\[/b\](?=[ \t]+[^\s\[]))?",
    re.IGNORECASE | re.DOTALL,
)
_STEAM_BBCODE_URL_RE = re.compile(
    r"\[url(?:=[^\]]*)?\](?P<text>.*?)\[/url\]",
    re.IGNORECASE | re.DOTALL,
)
_STEAM_BBCODE_GAMEPLAY_HEADING_RE = re.compile(
    r"\[h[1-6]\]\s*\[b\]\s*Gameplay Update\s*\[/b\]\s*\[/h[1-6]\]",
    re.IGNORECASE,
)
_STEAM_BBCODE_FORMAT_RE = re.compile(
    r"\[/?(?:b|i|u|s|strike|spoiler|quote)\s*\]",
    re.IGNORECASE,
)
_STEAM_BBCODE_LIST_ITEM_CLOSE_RE = re.compile(r"\[[ \t]*/[ \t]*\*[ \t]*\]", re.IGNORECASE)
_STEAM_DECORATIVE_SEPARATOR_LINE_RE = re.compile(r"-{2,}")


def _steam_article_breaks(value: str) -> str:
    """Use the same block boundaries for heading metadata and visible change text."""
    # Inline artwork is decorative content; catalog-backed hero/item/objective
    # images are projected separately, so do not let raw image tokens become
    # visible change rows or translation input.
    def replace_image(match: re.Match[str]) -> str:
        lead = match.group("lead") or ""
        title = match.group("title") or ""
        # Steam sometimes runs the body straight after an all-caps banner.
        # Leave ordinary inline emphasis and leading acronyms in their paragraph.
        if title.isupper() and len(title.split()) > 1:
            return f"\n{lead}\n"
        return f"\n{lead}"

    return _STEAM_BBCODE_IMAGE_RE.sub(replace_image, value)


def _normalize_steam_bbcode(value: str) -> str:
    value = _steam_article_breaks(value)
    # Match HTML anchor behavior: retain visible anchor text and discard the
    # BBCode URL wrapper rather than exposing link markup to patch changes.
    value = _STEAM_BBCODE_URL_RE.sub(lambda match: match.group("text"), value)
    # This h3 is a document label, not a patch change. Scope headers below are
    # converted to parser markers; discard this enclosing section label.
    value = _STEAM_BBCODE_GAMEPLAY_HEADING_RE.sub("\n", value)
    value = _STEAM_BBCODE_SCOPE_RE.sub(
        lambda match: f"\n[{match.group('scope').title()}]\n",
        value,
    )
    value = re.sub(r"\[\*\]", "\n- ", value, flags=re.IGNORECASE)
    # Valve uses [/*] to close list items in some patch bodies. Treat it as
    # structure so it cannot become a user-visible or translatable change row.
    value = _STEAM_BBCODE_LIST_ITEM_CLOSE_RE.sub("\n", value)
    value = _STEAM_BBCODE_BLOCK_RE.sub("\n", value)
    value = _STEAM_BBCODE_FORMAT_RE.sub("", value)
    return value


def _excerpt(value: str, *, max_length: int = 260) -> str:
    compact = " ".join(value.split())
    if len(compact) <= max_length:
        return compact
    return compact[: max_length - 1].rstrip() + "…"


def _source_datetime(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        parsed = datetime.fromtimestamp(int(value), tz=UTC)
    else:
        normalized = str(value or "").strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            raise ValueError("External content timestamp must include a timezone.")
        parsed = parsed.astimezone(UTC)
    if parsed.year < 2010 or parsed > datetime.now(UTC) + SOURCE_DATE_MAX_FUTURE_SKEW:
        raise ValueError("External content timestamp is outside the accepted range.")
    return parsed


def _https_url(
    value: Any,
    *,
    host_suffixes: tuple[str, ...] | None = None,
    hosts: tuple[str, ...] | None = None,
) -> str:
    normalized = str(value or "").strip()
    parsed = urlparse(normalized)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise ValueError("External content URL must use HTTPS.")
    if host_suffixes is not None and not any(
        host == suffix or host.endswith(f".{suffix}") for suffix in host_suffixes
    ):
        raise ValueError("External content URL host is not allowed.")
    if hosts is not None and host not in hosts:
        raise ValueError("External content URL host is not allowed.")
    return normalized[:1000]


def _validated_hero_image_url(value: Any) -> str | None:
    """Accept only bounded raster URLs on the known Deadlock image CDN."""
    try:
        normalized = _https_url(value, hosts=("assets-bucket.deadlock-api.com",))
    except ValueError:
        return None
    parsed = urlparse(normalized)
    try:
        port = parsed.port
    except ValueError:
        return None
    decoded_path = unquote(parsed.path)
    if (
        parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
        or not decoded_path.startswith("/")
        or any(part in {".", ".."} for part in decoded_path.split("/"))
        or any(character in decoded_path for character in ("\\", "\x00"))
        or not parsed.path.lower().endswith((".png", ".webp", ".jpg", ".jpeg", ".avif"))
    ):
        return None
    return normalized


def _hero_image_candidates(
    hero: dict[str, Any] | None,
    *,
    supplemental_images: dict[str, Any] | None = None,
    previous_candidates: list[Any] | None = None,
) -> list[str]:
    """Return the current source first, then distinct known alternates, capped at four."""
    source_values: list[Any] = []
    if isinstance(hero, dict):
        source_values.extend((hero.get("hero_image_url"), hero.get("icon_url")))
    source_values.extend(previous_candidates or [])
    if isinstance(hero, dict):
        previous = hero.get("hero_image_candidates")
        if isinstance(previous, list):
            source_values.extend(previous)
    images = supplemental_images if isinstance(supplemental_images, dict) else {}
    source_values.extend(
        images.get(key)
        for key in (
            "icon_hero_card_webp",
            "icon_hero_card",
            "icon_image_small_webp",
            "icon_image_small",
        )
    )
    result: list[str] = []
    seen: set[str] = set()
    for value in source_values:
        candidate = _validated_hero_image_url(value)
        if candidate is None or candidate in seen:
            continue
        seen.add(candidate)
        result.append(candidate)
        if len(result) == MAX_HERO_IMAGE_CANDIDATES:
            break
    return result


def _asset_catalog_has_current_hero_image_candidates(catalog: Any) -> bool:
    return (
        isinstance(catalog, dict)
        and type(catalog.get("hero_image_candidates_version")) is int
        and catalog.get("hero_image_candidates_version") == HERO_IMAGE_CANDIDATES_VERSION
        and not catalog.get("hero_image_candidates_pending")
    )


def _asset_catalog_has_current_ability_stat_contract(catalog: Any) -> bool:
    return (
        isinstance(catalog, dict)
        and type(catalog.get("ability_stat_contract_version")) is int
        and catalog.get("ability_stat_contract_version") == ABILITY_STAT_CONTRACT_VERSION
    )


def _asset_catalog_is_ready(catalog: Any) -> bool:
    return (
        _asset_catalog_has_current_hero_image_candidates(catalog)
        and _asset_catalog_has_current_ability_stat_contract(catalog)
    )


def _previous_hero_image_candidates(
    previous_heroes: dict[str, Any],
    *,
    hero_name: str,
    hero_slug: str,
    hero_id: Any,
) -> list[Any]:
    canonical_name = hero_name.casefold()
    previous_hero = next(
        (
            value
            for value in previous_heroes.values()
            if isinstance(value, dict)
            and (
                str(value.get("name") or "").casefold() == canonical_name
                or _normalize_hero_slug(value.get("slug")) == hero_slug
                or (
                    hero_id is not None
                    and str(value.get("id") or value.get("hero_id") or "")
                    == str(hero_id)
                )
            )
        ),
        None,
    )
    if not isinstance(previous_hero, dict):
        return []
    candidates = [previous_hero.get("hero_image_url"), previous_hero.get("icon_url")]
    previous_list = previous_hero.get("hero_image_candidates")
    if isinstance(previous_list, list):
        candidates.extend(previous_list)
    return candidates


def _patch_lines(content: str) -> list[str]:
    expanded = STEAM_CLAN_IMAGE_RE.sub(
        lambda match: (
            f"\n{STEAM_CLAN_IMAGE_BASE_URL}/{match.group('clan_id')}/{match.group('asset')}\n"
        ),
        content,
    )
    expanded = re.sub(r"(?<=\S)-\s+(?=[A-Z])", "\n- ", expanded)
    expanded = re.sub(r"\b(Mid[- ]Boss)\s*:", r"\n\1:", expanded, flags=re.IGNORECASE)
    return [
        line.strip().removeprefix("-").strip()
        for line in expanded.splitlines()
        if line.strip().removeprefix("-").strip()
    ]


def _change_chunks(value: str, *, max_length: int = 1000) -> list[str]:
    remaining = re.sub(
        r"https://clan\.fastly\.steamstatic\.com/images/\d+/"
        r"[a-f0-9]{32,64}\.(?:avif|gif|jpe?g|png|webp)",
        " ",
        value,
        flags=re.IGNORECASE,
    ).strip()
    if STEAM_CLAN_IMAGE_RE.fullmatch(remaining) or re.fullmatch(
        r"https://clan\.fastly\.steamstatic\.com/images/\d+/"
        r"[a-f0-9]{32,64}\.(?:avif|gif|jpe?g|png|webp)",
        remaining,
        flags=re.IGNORECASE,
    ):
        return []
    chunks: list[str] = []
    while len(remaining) > max_length:
        split_at = max(
            remaining.rfind(marker, 0, max_length + 1) + 1
            for marker in (". ", "? ", "! ", "; ", ": ")
        )
        if split_at < max_length // 2:
            split_at = remaining.rfind(" ", 0, max_length + 1)
        if split_at <= 0:
            split_at = max_length
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _apply_patch_change_groups(
    sections: list[dict[str, Any]],
    source_groups: Any,
) -> None:
    """Attach source-derived indexes only when all list items align exactly."""
    if not isinstance(source_groups, list):
        return
    for source_group in source_groups:
        if not isinstance(source_group, dict):
            continue
        heading = str(source_group.get("heading") or "")
        source_items = source_group.get("items")
        if (
            not heading
            or not isinstance(source_items, list)
            or not source_items
            or any(not isinstance(item, str) for item in source_items)
        ):
            continue
        heading_chunks = _change_chunks(heading)
        expected = list(heading_chunks)
        for source_item in source_items:
            expected.extend(_change_chunks(source_item))
        if not heading_chunks or len(expected) <= len(heading_chunks):
            continue
        candidates: list[tuple[dict[str, Any], int]] = []
        for section in sections:
            owners = [section]
            owners.extend(
                ability
                for ability in section.get("abilities", [])
                if isinstance(ability, dict)
            )
            for owner in owners:
                changes = owner.get("changes")
                if not isinstance(changes, list):
                    continue
                starts = [
                    index
                    for index in range(len(changes) - len(expected) + 1)
                    if changes[index:index + len(expected)] == expected
                ]
                candidates.extend((owner, start) for start in starts)
        if len(candidates) == 1:
            owner, start = candidates[0]
            descriptor = {
                "heading_index": start,
                "description_start": start + len(heading_chunks),
                "description_end": start + len(expected),
            }
            groups = owner.get("change_groups")
            if not isinstance(groups, list):
                groups = []
                owner["change_groups"] = groups
            if not any(
                isinstance(group, dict)
                and all(
                    type(group.get(key)) is int and group.get(key) == value
                    for key, value in descriptor.items()
                )
                for group in groups
            ):
                groups.append(descriptor)


def _apply_patch_change_headings(sections: list[dict[str, Any]], sources: Any) -> None:
    """Attach heading indexes only when source text maps to one change owner."""
    if not isinstance(sources, list):
        return
    for source in sources:
        heading = str(source or "").strip()
        expected = _change_chunks(heading)
        if not expected:
            continue
        candidates: list[tuple[dict[str, Any], int]] = []
        for section in sections:
            owners = [section]
            owners.extend(
                ability for ability in section.get("abilities", []) if isinstance(ability, dict)
            )
            for owner in owners:
                changes = owner.get("changes")
                if not isinstance(changes, list):
                    continue
                candidates.extend(
                    (owner, index)
                    for index in range(len(changes) - len(expected) + 1)
                    if changes[index:index + len(expected)] == expected
                )
        if len(candidates) == 1:
            owner, index = candidates[0]
            indexes = owner.setdefault("change_headings", [])
            if index not in indexes:
                indexes.append(index)


def _apply_patch_change_lists(sections: list[dict[str, Any]], sources: Any) -> None:
    """Attach list ranges only when all items map to one owner and sequence."""
    if not isinstance(sources, list):
        return
    for source in sources:
        if not isinstance(source, dict):
            continue
        items = source.get("items")
        if not isinstance(items, list) or not items or any(not isinstance(item, str) for item in items):
            continue
        expected = [chunk for item in items for chunk in _change_chunks(item)]
        if not expected:
            continue
        candidates: list[tuple[dict[str, Any], int]] = []
        for section in sections:
            owners = [section]
            owners.extend(
                ability for ability in section.get("abilities", []) if isinstance(ability, dict)
            )
            for owner in owners:
                changes = owner.get("changes")
                if isinstance(changes, list):
                    candidates.extend(
                        (owner, index)
                        for index in range(len(changes) - len(expected) + 1)
                        if changes[index:index + len(expected)] == expected
                    )
        if len(candidates) == 1:
            owner, start = candidates[0]
            end = start + len(expected)
            if any(
                isinstance(group, dict)
                and type(group.get("description_start")) is int
                and type(group.get("description_end")) is int
                and start >= group["description_start"]
                and end <= group["description_end"]
                for group in owner.get("change_groups", [])
            ):
                continue
            owner.setdefault("change_lists", []).append(
                {"start": start, "end": end, "ordered": source.get("ordered") is True}
            )


def _is_official_deadlock_announcement(item: dict[str, Any]) -> bool:
    feed_label = str(item.get("feedlabel") or "").strip().casefold()
    source_path = urlparse(str(item.get("url") or "")).path.casefold()
    return (
        feed_label == "community announcements"
        or "/steam_community_announcements/" in source_path
    )


def _asset_url(public_path: Any) -> str | None:
    normalized = str(public_path or "").strip()
    if (
        not normalized.startswith("/assets/")
        or any(character in normalized for character in ("?", "#", "\\", "\x00"))
        or any(segment in {".", ".."} for segment in normalized.split("/"))
    ):
        return None
    return f"{DEADLOCK_ASSET_BASE_URL}{normalized}"


def _localized_catalog_text(value: Any, *, max_length: int) -> str | None:
    """Return safe Russian-first plain text from localized game catalog data."""
    if isinstance(value, dict):
        localized = value.get("byLanguage")
        candidate = (
            localized.get("russian") if isinstance(localized, dict) else None
        ) or value.get("english")
    else:
        candidate = value
    if not isinstance(candidate, str) or not candidate.strip():
        return None
    # The source contains HTML and inline game tokens; neither is browser markup.
    plain = _plain_text(candidate, max_length=max_length)
    plain = re.sub(r"\{[gs]:[^{}]{1,160}\}", "", plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain or None


def _has_russian_catalog_text(value: Any) -> bool:
    localized = value.get("byLanguage") if isinstance(value, dict) else None
    return bool(
        isinstance(localized, dict)
        and isinstance(localized.get("russian"), str)
        and localized["russian"].strip()
    )


def _strip_named_change_prefix(change: str, name: str) -> str:
    suffix = change[len(name):] if change[:len(name)].casefold() == name.casefold() else change
    if suffix == change or (suffix and suffix[0] not in " \t:-–—"):
        return change.strip()
    normalized = suffix.lstrip(" \t:-–—").strip()
    if not normalized:
        return change.strip()
    for index, character in enumerate(normalized):
        if character.isalpha():
            return normalized[:index] + character.upper() + normalized[index + 1:]
    return normalized


def _patch_scope_heading(line: str) -> str | None:
    normalized = " ".join(line.split()).casefold()
    if normalized.startswith(r"\[") and normalized.endswith("]"):
        normalized = normalized[1:]
    if len(normalized) >= 2 and normalized[0] == "[" and normalized[-1] == "]":
        label = normalized[1:-1].strip()
    elif normalized.endswith(":"):
        label = normalized[:-1].strip()
    elif normalized in PATCH_SCOPE_HEADINGS:
        label = normalized
    else:
        return None
    return PATCH_SCOPE_HEADINGS.get(label)


def _patch_mode_heading(line: str) -> str | None:
    normalized = " ".join(line.split()).casefold()
    if len(normalized) >= 2 and normalized[0] == "[" and normalized[-1] == "]":
        label = normalized[1:-1].strip()
    elif normalized.endswith(":"):
        label = normalized[:-1].strip()
    else:
        label = normalized
    return PATCH_MODE_HEADINGS.get(label)


def _has_whole_token_anchor(line: str, alias: str) -> bool:
    return re.search(
        rf"(?<![a-z0-9_]){re.escape(alias)}(?![a-z0-9_])",
        line,
        re.IGNORECASE,
    ) is not None


def _objective_scope_key(line: str) -> str | None:
    matches = {
        objective_key
        for objective_key, definition in OBJECTIVE_DEFINITIONS.items()
        if any(
            _has_whole_token_anchor(line, alias)
            for alias in definition["aliases"]
        )
    }
    return next(iter(matches)) if len(matches) == 1 else None


def _objective_prefix_match(line: str) -> tuple[str, str] | None:
    lowered = line.casefold()
    for alias, objective_key in OBJECTIVE_PREFIX_ALIASES:
        if not lowered.startswith(alias):
            continue
        suffix = line[len(alias):]
        if not suffix or suffix[0] in " \t\r\n:-–—":
            return objective_key, alias
    return None


def _strip_objective_prefix(line: str, alias: str) -> str:
    return _strip_named_change_prefix(line, alias)


def _objective_catalog(
    icon_payload: dict[str, Any] | None,
    previous_catalog: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    previous_objectives = (
        previous_catalog.get("objectives")
        if isinstance(previous_catalog, dict)
        and isinstance(previous_catalog.get("objectives"), dict)
        else {}
    )
    minimap_icons = (
        icon_payload.get("minimap")
        if isinstance(icon_payload, dict) and isinstance(icon_payload.get("minimap"), dict)
        else {}
    )
    objectives: dict[str, dict[str, Any]] = {}
    for objective_key, definition in OBJECTIVE_DEFINITIONS.items():
        icon_url: str | None = None
        previous_objective = previous_objectives.get(objective_key)
        if isinstance(previous_objective, dict) and previous_objective.get("icon_url"):
            try:
                icon_url = _https_url(
                    previous_objective["icon_url"],
                    host_suffixes=DEADLOCK_API_ASSET_HOST_SUFFIXES,
                )
            except ValueError:
                pass
        candidate = minimap_icons.get(definition["icon_key"])
        if candidate:
            try:
                icon_url = _https_url(
                    candidate,
                    host_suffixes=DEADLOCK_API_ASSET_HOST_SUFFIXES,
                )
            except ValueError:
                pass
        objectives[objective_key] = {
            "name": definition["title"],
            "icon_url": icon_url,
        }
    return objectives


def _build_asset_catalog(
    hero_payload: dict[str, Any],
    item_payload: dict[str, Any],
    rank_payload: list[dict[str, Any]] | None = None,
    *,
    supplemental_hero_payload: list[dict[str, Any]] | None = None,
    supplemental_item_payload: list[dict[str, Any]] | None = None,
    localized_supplemental_hero_payload: list[dict[str, Any]] | None = None,
    localized_supplemental_item_payload: list[dict[str, Any]] | None = None,
    icon_payload: dict[str, Any] | None = None,
    previous_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    heroes: dict[str, Any] = {}
    primary_heroes_by_slug: dict[str, dict[str, Any]] = {}
    primary_heroes_by_id: dict[str, dict[str, Any]] = {}
    previous_heroes = (
        previous_catalog.get("heroes")
        if isinstance(previous_catalog, dict) and isinstance(previous_catalog.get("heroes"), dict)
        else {}
    )
    for hero in hero_payload.get("heroes") or []:
        display_name = str((hero.get("displayName") or {}).get("english") or "").strip()
        if not display_name:
            continue
        canonical_name = "The Doorman" if display_name == "Doorman" else display_name
        abilities: dict[str, Any] = {}
        for ability in hero.get("abilities") or []:
            ability_names = ability.get("displayName") or {}
            ability_name = str(ability_names.get("english") or "").strip()
            if not ability_name or ability_name.startswith("ability_"):
                continue
            icon = _asset_url(((ability.get("assets") or {}).get("icon") or {}).get("publicPath"))
            abilities[ability_name.lower()] = {
                "id": ability.get("id"),
                "slug": str(ability.get("slug") or ability.get("class_name") or "").strip().casefold() or None,
                "name": ability_name,
                "display_name": _localized_catalog_text(ability_names, max_length=120),
                "description": _localized_catalog_text(
                    ability.get("description"), max_length=2400
                ),
                "description_requires_translation": bool(
                    _localized_catalog_text(ability.get("description"), max_length=2400)
                    and not _has_russian_catalog_text(ability.get("description"))
                ),
                "russian_metadata_available": _has_russian_catalog_text(ability_names)
                and _has_russian_catalog_text(ability.get("description")),
                "icon_url": icon,
            }
        assets = hero.get("assets") or {}
        hero_value = {
            "name": canonical_name,
            "hero_id": hero.get("heroId") if isinstance(hero.get("heroId"), int) else None,
            "display_name": _localized_catalog_text(hero.get("displayName"), max_length=120),
            "description": _localized_catalog_text(hero.get("lore"), max_length=8000),
            "description_requires_translation": bool(
                _localized_catalog_text(hero.get("lore"), max_length=8000)
                and not _has_russian_catalog_text(hero.get("lore"))
            ),
            "russian_metadata_available": _has_russian_catalog_text(hero.get("displayName"))
            and _has_russian_catalog_text(hero.get("lore")),
            "slug": str(hero.get("slug") or "").strip(),
            "icon_url": _asset_url(
                ((assets.get("card") or {}).get("publicPath"))
                or ((assets.get("portrait") or {}).get("publicPath"))
                or ((assets.get("icon") or {}).get("publicPath"))
            ),
            "hero_image_url": _asset_url(
                ((assets.get("card") or {}).get("publicPath"))
                or ((assets.get("portrait") or {}).get("publicPath"))
                or ((assets.get("icon") or {}).get("publicPath"))
            ),
            "abilities": abilities,
        }
        hero_value["hero_image_candidates"] = _hero_image_candidates(hero_value)
        heroes[display_name.lower()] = hero_value
        source_slug = _normalize_hero_slug(hero.get("slug"))
        if source_slug:
            primary_heroes_by_slug[source_slug] = hero_value
        source_id = hero.get("id")
        source_hero_id = hero.get("heroId")
        if isinstance(source_id, (int, str)) and str(source_id).strip():
            primary_heroes_by_id[str(source_id).strip()] = hero_value
        if isinstance(source_hero_id, (int, str)) and str(source_hero_id).strip():
            primary_heroes_by_id[str(source_hero_id).strip()] = hero_value
        if display_name.casefold() in {"doorman", "the doorman"}:
            heroes["doorman"] = hero_value
            heroes["the doorman"] = hero_value

    supplemental_sources_available = (
        supplemental_hero_payload is not None and supplemental_item_payload is not None
    )
    supplemental_heroes = {
        str(hero.get("name") or "").strip().casefold(): hero
        for hero in supplemental_hero_payload or []
        if isinstance(hero, dict)
        and str(hero.get("name") or "").strip()
        and hero.get("player_selectable") is True
        and hero.get("disabled") is False
        and str(hero.get("development_state") or "").casefold() == "release"
    }
    supplemental_hero_class_names = [
        str(hero.get("class_name") or "").strip().casefold()
        for hero in supplemental_heroes.values()
        if str(hero.get("class_name") or "").strip()
    ]
    supplemental_items = {
        str(item.get("class_name") or "").strip().casefold(): item
        for item in supplemental_item_payload or []
        if isinstance(item, dict) and str(item.get("class_name") or "").strip()
    }
    localized_heroes_by_id = {
        str(hero.get("id")): hero
        for hero in localized_supplemental_hero_payload or []
        if isinstance(hero, dict) and hero.get("id") is not None
    }
    localized_heroes_by_class = {
        str(hero.get("class_name") or "").strip().casefold(): hero
        for hero in localized_supplemental_hero_payload or []
        if isinstance(hero, dict) and str(hero.get("class_name") or "").strip()
    }
    localized_items = {
        str(item.get("class_name") or "").strip().casefold(): item
        for item in localized_supplemental_item_payload or []
        if isinstance(item, dict) and str(item.get("class_name") or "").strip()
    }
    for source_name, hero in (
        supplemental_heroes.items() if supplemental_sources_available else ()
    ):
        canonical_name = "The Doorman" if source_name in {"doorman", "the doorman"} else str(hero["name"]).strip()
        canonical_key = canonical_name.casefold()
        class_name = str(hero.get("class_name") or "").strip()
        source_slug = _normalize_hero_slug(class_name)
        source_id = hero.get("id")
        localized_hero = (
            localized_heroes_by_id.get(str(source_id))
            or localized_heroes_by_class.get(class_name.casefold())
        )
        existing = (
            heroes.get(canonical_key)
            or primary_heroes_by_slug.get(source_slug)
            or (
                primary_heroes_by_id.get(str(source_id).strip())
                if isinstance(source_id, (int, str)) and str(source_id).strip()
                else None
            )
        )
        images = hero.get("images") if isinstance(hero.get("images"), dict) else {}
        previous_candidates = _previous_hero_image_candidates(
            previous_heroes,
            hero_name=canonical_name,
            hero_slug=source_slug,
            hero_id=source_id,
        )
        if existing is not None:
            if isinstance(hero.get("id"), int) and hero["id"] > 0:
                existing.setdefault("id", hero["id"])
            if class_name:
                existing.setdefault("class_name", class_name)
                existing.setdefault("source", "deadlock-api")
            image_candidates = _hero_image_candidates(
                existing,
                supplemental_images=images,
                previous_candidates=previous_candidates,
            )
            existing["hero_image_candidates"] = image_candidates
            if image_candidates:
                existing["hero_image_url"] = image_candidates[0]
            if isinstance(localized_hero, dict):
                localized_description = localized_hero.get("description")
                russian_lore = _plain_text(
                    str((localized_description or {}).get("lore") or ""),
                    max_length=8000,
                )
                english_description = hero.get("description")
                english_lore = _plain_text(
                    str((english_description or {}).get("lore") or ""),
                    max_length=8000,
                )
                lore = russian_lore or english_lore
                localized_name = str(localized_hero.get("name") or "").strip()
                if localized_name:
                    existing["display_name"] = localized_name
                if lore:
                    existing["description"] = lore
                    existing["description_requires_translation"] = bool(
                        english_lore and not russian_lore
                    )
                existing["hero_id"] = hero.get("id")
                existing["russian_metadata_available"] = bool(localized_name and russian_lore)
            _merge_hero_abilities(
                existing,
                _supplemental_hero_abilities(
                    hero,
                    supplemental_items,
                    localized_items,
                    supplemental_hero_class_names=supplemental_hero_class_names,
                ),
            )
            continue
        hero_id = hero.get("id")
        if not class_name or not isinstance(hero_id, int) or hero_id <= 0:
            continue
        abilities = _supplemental_hero_abilities(
            hero,
            supplemental_items,
            localized_items,
            supplemental_hero_class_names=supplemental_hero_class_names,
        )
        images = hero.get("images") if isinstance(hero.get("images"), dict) else {}
        localized_description = (
            localized_hero.get("description") if isinstance(localized_hero, dict) else None
        )
        russian_lore = _plain_text(
            str((localized_description or {}).get("lore") or ""),
            max_length=8000,
        )
        english_description = hero.get("description")
        english_lore = _plain_text(
            str((english_description or {}).get("lore") or ""),
            max_length=8000,
        )
        lore = russian_lore or english_lore
        localized_name = (
            str(localized_hero.get("name") or "").strip()
            if isinstance(localized_hero, dict)
            else ""
        )
        hero_value = {
            "id": hero_id,
            "hero_id": hero_id,
            "class_name": class_name,
            "name": canonical_name,
            "display_name": localized_name or None,
            "description": lore or None,
            "description_requires_translation": bool(english_lore and not russian_lore),
            "russian_metadata_available": bool(localized_name and russian_lore),
            "slug": source_slug,
            "source": "deadlock-api",
            "icon_url": None,
            "hero_image_url": None,
            "abilities": abilities,
        }
        hero_value["hero_image_candidates"] = _hero_image_candidates(
            hero_value,
            supplemental_images=images,
            previous_candidates=_previous_hero_image_candidates(
                previous_heroes,
                hero_name=canonical_name,
                hero_slug=source_slug,
                hero_id=hero_id,
            ),
        )
        if hero_value["hero_image_candidates"]:
            hero_value["hero_image_url"] = hero_value["hero_image_candidates"][0]
            hero_value["icon_url"] = hero_value["hero_image_candidates"][0]
        heroes[canonical_key] = hero_value
        if canonical_key in {"doorman", "the doorman"}:
            heroes["doorman"] = hero_value
            heroes["the doorman"] = hero_value

    for previous_key, previous_hero in (
        previous_heroes.items() if not supplemental_sources_available else ()
    ):
        if not isinstance(previous_hero, dict) or previous_hero.get("source") != "deadlock-api":
            continue
        canonical_name = str(previous_hero.get("name") or "").strip()
        if not canonical_name:
            continue
        canonical_key = canonical_name.casefold()
        previous_slug = _normalize_hero_slug(previous_hero.get("slug"))
        previous_id = previous_hero.get("id")
        existing = (
            heroes.get(canonical_key)
            or primary_heroes_by_slug.get(previous_slug)
            or (
                primary_heroes_by_id.get(str(previous_id).strip())
                if isinstance(previous_id, (int, str)) and str(previous_id).strip()
                else None
            )
        )
        if existing is not None:
            _merge_hero_abilities(existing, previous_hero.get("abilities") or {})
        elif canonical_key not in heroes:
            heroes[canonical_key] = previous_hero

    items: dict[str, Any] = {}
    for item in item_payload.get("items") or []:
        display_name = str((item.get("displayName") or {}).get("english") or "").strip()
        category = str((item.get("shop") or {}).get("category") or "").strip().lower()
        if not display_name or category not in {"weapon", "vitality", "spirit"}:
            continue
        assets = item.get("assets") or {}
        icon_asset = assets.get("shopIcon") or assets.get("icon") or {}
        items[display_name.lower()] = {
            "name": display_name,
            "slug": str(item.get("slug") or "").strip(),
            "category": category,
            "cost": (item.get("shop") or {}).get("cost"),
            "icon_url": _asset_url(icon_asset.get("publicPath")),
        }
    ranks: dict[str, dict[str, Any]] = {}
    rank_names_by_tier = {
        len(RANKS) - index: rank_name
        for index, rank_name in enumerate(RANKS)
    }
    for rank in rank_payload or []:
        tier = rank.get("tier")
        if not isinstance(tier, int) or tier not in rank_names_by_tier:
            continue
        rank_name = rank_names_by_tier[tier]
        image_url = ((rank.get("images") or {}).get("large_webp"))
        if not image_url:
            continue
        try:
            safe_image_url = _https_url(
                image_url,
                host_suffixes=DEADLOCK_API_ASSET_HOST_SUFFIXES,
            )
        except ValueError:
            continue
        ranks[rank_name.casefold()] = {
            "name": rank_name,
            "tier": tier,
            "icon_url": safe_image_url,
        }
    hero_candidates_pending = not supplemental_sources_available or any(
        isinstance(hero, dict)
        and hero.get("source") == "deadlock-api"
        and not hero.get("hero_image_candidates")
        and _bundled_hero_image_path(str(hero.get("name") or "")) is None
        for hero in {id(value): value for value in heroes.values()}.values()
    )
    return {
        "heroes": heroes,
        "items": items,
        "ranks": ranks,
        "objectives": _objective_catalog(icon_payload, previous_catalog),
        "hero_image_candidates_version": (
            HERO_IMAGE_CANDIDATES_VERSION if supplemental_sources_available else None
        ),
        "hero_image_candidates_pending": bool(hero_candidates_pending),
        "ability_stat_contract_version": ABILITY_STAT_CONTRACT_VERSION,
    }


def _supplemental_shop_items(payload: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Project released shop upgrades from the community item feed."""
    result: dict[str, dict[str, Any]] = {}
    for item in payload or []:
        if not isinstance(item, dict) or item.get("type") != "upgrade" or item.get("shopable") is not True:
            continue
        name = _plain_text(str(item.get("name") or ""), max_length=120)
        category = str(item.get("item_slot_type") or "").strip().casefold()
        if not name or category not in {"weapon", "vitality", "spirit"}:
            continue
        try:
            icon_url = _https_url(
                item.get("shop_image_webp") or item.get("image_webp") or item.get("image"),
                host_suffixes=DEADLOCK_API_ASSET_HOST_SUFFIXES,
            )
        except ValueError:
            icon_url = None
        cost = item.get("cost")
        result[name.casefold()] = {
            "name": name,
            "slug": str(item.get("class_name") or "").strip() or None,
            "category": category,
            "cost": cost if isinstance(cost, int) and cost >= 0 else None,
            "icon_url": icon_url,
        }
    return result


def _normalize_hero_slug(value: Any) -> str:
    slug = str(value or "").strip().casefold()
    return slug.removeprefix("hero_")


def _supplemental_hero_abilities(
    hero: dict[str, Any],
    supplemental_items: dict[str, dict[str, Any]],
    localized_items: dict[str, dict[str, Any]],
    *,
    supplemental_hero_class_names: list[str] | None = None,
) -> dict[str, Any]:
    slot_items = hero.get("items") if isinstance(hero.get("items"), dict) else {}
    referenced_classes = {
        str(class_name).strip().casefold()
        for class_name in slot_items.values()
        if isinstance(class_name, str) and class_name.strip()
    }
    abilities: dict[str, Any] = {}
    for slot in ("signature1", "signature2", "signature3", "signature4"):
        ability_class = str(slot_items.get(slot) or "").strip().casefold()
        ability = supplemental_items.get(ability_class)
        if not isinstance(ability, dict) or str(ability.get("type") or "").casefold() != "ability":
            continue
        ability_name = str(ability.get("name") or "").strip()
        if not ability_name:
            continue
        icon_url: str | None = None
        try:
            icon_url = _https_url(
                ability.get("image"),
                host_suffixes=DEADLOCK_API_ASSET_HOST_SUFFIXES,
            )
        except ValueError:
            pass
        localized_ability = localized_items.get(ability_class)
        english_ability = supplemental_items.get(ability_class)
        localized_description = (
            localized_ability.get("description")
            if isinstance(localized_ability, dict)
            else None
        )
        russian_description = _plain_text(
            str((localized_description or {}).get("desc") or ""),
            max_length=2400,
        )
        english_description = (
            english_ability.get("description")
            if isinstance(english_ability, dict)
            else None
        )
        english_description_text = _plain_text(
            str((english_description or {}).get("desc") or ""),
            max_length=2400,
        )
        description = russian_description or english_description_text
        description = re.sub(r"\{[gs]:[^{}]{1,160}\}", "", description)
        stats = _localized_ability_stats(english_ability, localized_ability)
        stats_pending = _ability_stats_pending(english_ability, localized_ability)
        abilities[ability_name.casefold()] = {
            "id": ability.get("id"),
            "slug": ability_class,
            "name": ability_name,
            "display_name": (
                str(localized_ability.get("name") or "").strip() or None
                if isinstance(localized_ability, dict)
                else None
            ),
            "description": description or None,
            "description_requires_translation": bool(
                description and not russian_description
            ),
            "russian_metadata_available": bool(
                isinstance(localized_ability, dict)
                and str(localized_ability.get("name") or "").strip()
                and russian_description
            ),
            "stats": stats,
            "stats_pending": stats_pending,
            "icon_url": icon_url,
        }
    # Patchable auxiliary abilities can be exported outside signature slots
    # as either weapon or ability assets. Ability assets need an exact unique
    # hero-class prefix: ordinary weapon_melee slots describe hero-level
    # mechanics and do not establish ownership of a new ability card. Existing
    # explicitly referenced weapon auxiliaries retain their catalog precedence.
    hero_class_name = str(hero.get("class_name") or "").strip().casefold()
    hero_class_match = re.fullmatch(r"hero_([a-z0-9]+(?:_[a-z0-9]+)*)", hero_class_name)
    owner_classes = supplemental_hero_class_names or [hero_class_name]
    auxiliary_candidates: dict[str, list[dict[str, Any]]] = {}
    if hero_class_match is not None:
        for ability_class, ability in supplemental_items.items():
            if (
                not ability_class.startswith("ability_")
                or str(ability.get("type") or "").casefold() not in {"weapon", "ability"}
            ):
                continue
            ability_type = str(ability.get("type") or "").casefold()
            explicitly_referenced = ability_class in referenced_classes
            candidate_owners = []
            for owner_class in owner_classes:
                owner_match = re.fullmatch(
                    r"hero_([a-z0-9]+(?:_[a-z0-9]+)*)",
                    str(owner_class).strip().casefold(),
                )
                if owner_match is not None and ability_class.startswith(
                    f"ability_{owner_match.group(1)}_"
                ):
                    candidate_owners.append(str(owner_class).strip().casefold())
            if ability_type == "ability" and candidate_owners != [hero_class_name]:
                continue
            if ability_type == "weapon" and not explicitly_referenced and candidate_owners != [hero_class_name]:
                continue
            catalog_name = str(ability.get("name") or "").strip()
            if not catalog_name or catalog_name.casefold() == ability_class:
                continue
            ability_alias = catalog_name.casefold()
            if ability_alias in abilities:
                continue
            try:
                icon_url = _https_url(
                    ability.get("image"),
                    host_suffixes=DEADLOCK_API_ASSET_HOST_SUFFIXES,
                )
            except ValueError:
                continue
            if icon_url is None:
                continue
            localized_ability = localized_items.get(ability_class)
            localized_name = (
                str(localized_ability.get("name") or "").strip()
                if isinstance(localized_ability, dict)
                else ""
            )
            auxiliary_candidates.setdefault(ability_alias, []).append(
                {
                    "id": ability.get("id"),
                    "slug": ability_class,
                    "name": catalog_name,
                    "display_name": localized_name or None,
                    "russian_metadata_available": bool(localized_name),
                    "icon_url": icon_url,
                    "patch_only": True,
                }
            )
    for ability_alias, candidates in auxiliary_candidates.items():
        if len(candidates) == 1 and ability_alias not in abilities:
            abilities[ability_alias] = candidates[0]
    return abilities


_NUMERIC_STAT_VALUE_RE = re.compile(
    r"^[+-]?\d+(?:[.,]\d+)?(?:m|s|%|hp)?(?:\s*(?:/|–|-)\s*"
    r"[+-]?\d+(?:[.,]\d+)?(?:m|s|%|hp)?)*$",
    re.IGNORECASE,
)

_NONNEGATIVE_BASE_STAT_KEYS = frozenset(
    {
        "AbilityCastDelay",
        "AbilityChannelTime",
        "AbilityCooldown",
        "AbilityCooldownBetweenCharge",
        "AbilityDuration",
        "AbilityPostCastDuration",
        "AbilityCastRange",
        "CastRange",
        "Range",
        "Radius",
    }
)
_SOURCE_PROPERTY_SEMANTICS: dict[str, tuple[str, str]] = {
    # These game-data properties omit their postfix despite encoding a unit.
    "BuffExtendPercentPerShot": ("percent", "percent"),
    "HealRegen": ("health", "healing"),
    "StaminaRestorePerHit": ("stamina", "restoration"),
}
_LOCALIZED_SOURCE_PROPERTY_LABELS = {
    # The Russian catalog drops the rate meaning from this explicit English
    # "Charge Rate" label and calls it charge accumulation instead.
    "ChargeGenPctScale": "Скорость накопления зарядов",
}
_SCALE_STAT_PROPERTY_KEYS = {
    "ETechPower": "TechPower",
    "ETechCooldown": "AbilityCooldown",
    "ETechRange": "AbilityCastRange",
    "ETechDuration": "AbilityDuration",
}


def _ability_stat_contract(
    property_key: Any,
    property_value: dict[str, Any],
    *,
    tier: int | None = None,
    upgrade: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep catalog stat identity and dimensional meaning beside display text."""
    key = str(property_key or "").strip()
    identity = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower().replace("-", "_")
    postfix = str(property_value.get("postfix") or "").strip()
    postfix_folded = postfix.casefold().replace(" ", "")
    if not postfix and key in _SOURCE_PROPERTY_SEMANTICS:
        unit, stat_type = _SOURCE_PROPERTY_SEMANTICS[key]
    elif "%/s" in postfix_folded or "%/сек" in postfix_folded:
        unit, stat_type = "percent_per_second", "rate"
    elif postfix_folded in {"s", "sec", "secs", "second", "seconds", "с.", "сек", "сек."}:
        unit, stat_type = "seconds", "duration"
    elif postfix_folded in {"m", "meter", "meters", "м"}:
        unit, stat_type = "meters", "distance"
    elif "%" in postfix_folded:
        unit, stat_type = "percent", "percent"
    elif "charge" in key.casefold() or key in {"AbilityCharges", "AbilityChargesInitial"}:
        unit, stat_type = "count", "count"
    else:
        unit, stat_type = "source_unspecified", "scalar"

    scale_function = property_value.get("scale_function")
    scaling: dict[str, str] | None = None
    if isinstance(scale_function, dict):
        scale_stat = str(scale_function.get("specific_stat_scale_type") or "").strip()
        coefficient = str(scale_function.get("stat_scale") or "").strip()
        if scale_stat and coefficient and _NUMERIC_STAT_VALUE_RE.fullmatch(coefficient):
            function_name = str(scale_function.get("class_name") or "").strip()
            scaling = {
                "stat": scale_stat,
                "coefficient": coefficient,
                "function": function_name,
            }
            if function_name == "scale_function_healing_spirit_scale":
                scaling["display"] = "additive"

    upgrade_type: str | None = None
    if upgrade is not None:
        source_upgrade_type = str(upgrade.get("upgrade_type") or "").strip()
        upgrade_type_map = {
            "EAdd": "add",
            "EAddToBase": "add_to_base",
            "EAddToScale": "add_to_scale",
            "EMultiply": "multiply",
            "EMultiplyBase": "multiply_base",
            "EMultiplyScale": "multiply_scale",
        }
        upgrade_type = upgrade_type_map.get(source_upgrade_type) if source_upgrade_type else "add"
        if upgrade_type == "add_to_scale":
            scale_stat = str(upgrade.get("scale_stat_filter") or "").strip()
            coefficient = str(upgrade.get("bonus") or "").strip()
            if scale_stat and _NUMERIC_STAT_VALUE_RE.fullmatch(coefficient):
                scaling = {
                    "stat": scale_stat,
                    "coefficient": coefficient,
                    "function": "upgrade_add_to_scale",
                    "display": "additive",
                }
            stat_type, unit = "scale", "coefficient"
        elif upgrade_type == "multiply_scale":
            scale_stat = str(upgrade.get("scale_stat_filter") or "").strip()
            coefficient = str(upgrade.get("bonus") or "").strip()
            if scale_stat and _NUMERIC_STAT_VALUE_RE.fullmatch(coefficient):
                scaling = {
                    "stat": scale_stat,
                    "coefficient": coefficient,
                    "function": "upgrade_multiply_scale",
                }
            stat_type, unit = "scale_multiplier", "multiplier"
        elif upgrade_type == "multiply_base":
            # This operation's source bonus is a percent increase (33.33 means
            # +33.33%), unlike EMultiplyScale's direct factor (1.3333 means ×1.3333).
            stat_type, unit = "percent", "percent"
        elif source_upgrade_type and upgrade_type is None:
            # Unknown operations cannot safely be presented as additive deltas.
            stat_type, unit = "unsupported", "unknown"
    return {
        "identity": identity,
        "type": stat_type,
        "unit": unit,
        "tier": tier,
        "scaling": scaling,
        "upgrade_type": upgrade_type,
    }


def _is_valid_base_stat_value(property_key: Any, value: str, property_value: dict[str, Any]) -> bool:
    if not _has_nonzero_numeric_stat_value(value):
        return False
    key = str(property_key or "").strip()
    if key in _NONNEGATIVE_BASE_STAT_KEYS:
        numbers = re.findall(r"[+-]?\d+(?:[.,]\d+)?", value)
        if any(float(number.replace(",", ".")) < 0 for number in numbers):
            return False
    # Source disable_value is a sentinel for omission, not a playable stat.
    disable_value = str(property_value.get("disable_value") or "").strip()
    return not (disable_value and value == disable_value)


def _format_ability_stat_value(value: str, contract: dict[str, Any], postfix: str) -> str:
    rendered = re.sub(r"(?<=\d)[.](?=\d)", ",", value.strip())
    unit = contract.get("unit")
    suffix_patterns = {
        "seconds": r"\s*(?:s|с\.?|сек\.?)$",
        "meters": r"\s*(?:m|м)$",
        "percent": r"\s*%$",
        "percent_per_second": r"\s*%\s*/\s*(?:s|сек\.?|с\.?)$",
    }
    if unit in suffix_patterns:
        rendered = re.sub(suffix_patterns[unit], "", rendered, flags=re.IGNORECASE).strip()
        return f"{rendered} { {'seconds': 'с', 'meters': 'м', 'percent': '%', 'percent_per_second': '%/с'}[unit] }"
    if postfix:
        suffix = postfix.strip()
        if suffix.casefold() in {"s", "с.", "с", "сек.", "сек"}:
            suffix = "с"
        elif suffix.casefold() in {"m", "м"}:
            suffix = "м"
        elif suffix.casefold() == "%/s" or suffix.casefold() == "%/сек.":
            suffix = "%/с"
        elif suffix == "%":
            suffix = "%"
        if suffix.startswith("%"):
            return f"{rendered} {suffix}"
        return f"{rendered} {suffix}"
    return rendered


def _localized_ability_stats(
    english_ability: dict[str, Any] | None,
    localized_ability: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    english_properties = (
        english_ability.get("properties")
        if isinstance(english_ability, dict)
        and isinstance(english_ability.get("properties"), dict)
        else {}
    )
    localized_properties = (
        localized_ability.get("properties")
        if isinstance(localized_ability, dict)
        and isinstance(localized_ability.get("properties"), dict)
        else {}
    )
    stats: list[dict[str, Any]] = []
    for property_key, english_property in english_properties.items():
        if not isinstance(english_property, dict):
            continue
        localized_property = localized_properties.get(property_key)
        if not isinstance(localized_property, dict):
            localized_property = {}
        localized_label = _LOCALIZED_SOURCE_PROPERTY_LABELS.get(
            str(property_key), str(localized_property.get("label") or "").strip()
        )
        if not _is_user_facing_stat_label(localized_label, property_key):
            continue
        value = str(localized_property.get("value") or english_property.get("value") or "").strip()
        if not _is_valid_base_stat_value(property_key, value, english_property):
            continue
        postfix = str(
            localized_property.get("postfix") or english_property.get("postfix") or ""
        ).strip()
        contract = _ability_stat_contract(property_key, english_property)
        if contract["scaling"] and contract["scaling"].get("display") == "additive":
            scale = contract["scaling"]
            scale_property = localized_properties.get(_SCALE_STAT_PROPERTY_KEYS.get(scale["stat"], ""))
            scale_label = (
                str(scale_property.get("label") or "").strip()
                if isinstance(scale_property, dict)
                else ""
            )
            if scale_label:
                scale["label"] = scale_label
                value = f"{value} + {scale['coefficient']} × {scale_label}"
        stats.append(
            {
                "label": localized_label,
                "value": _format_ability_stat_value(value, contract, postfix),
                **contract,
            }
        )
    for tier, upgrade in enumerate(
        (english_ability or {}).get("upgrades") or [],
        start=1,
    ):
        if not isinstance(upgrade, dict):
            continue
        property_upgrades = upgrade.get("property_upgrades")
        if not isinstance(property_upgrades, list):
            continue
        for property_upgrade in property_upgrades:
            if not isinstance(property_upgrade, dict):
                continue
            property_key = str(property_upgrade.get("name") or "")
            localized_property = localized_properties.get(property_key)
            english_property = english_properties.get(property_key)
            if not isinstance(localized_property, dict) or not isinstance(english_property, dict):
                continue
            label = _LOCALIZED_SOURCE_PROPERTY_LABELS.get(
                property_key, str(localized_property.get("label") or "").strip()
            )
            raw_bonus = str(property_upgrade.get("bonus") or "").strip()
            if not _NUMERIC_STAT_VALUE_RE.fullmatch(raw_bonus):
                continue
            bonus = raw_bonus
            contract = _ability_stat_contract(
                property_key,
                english_property,
                tier=tier,
                upgrade=property_upgrade,
            )
            if property_upgrade.get("upgrade_type") and contract["upgrade_type"] is None:
                continue
            if contract["type"] in {"scale", "scale_multiplier"} and contract["scaling"]:
                scale_property = localized_properties.get(
                    _SCALE_STAT_PROPERTY_KEYS.get(contract["scaling"]["stat"], "")
                )
                scale_label = (
                    str(scale_property.get("label") or "").strip()
                    if isinstance(scale_property, dict)
                    else ""
                )
                if scale_label:
                    contract["scaling"]["label"] = scale_label
            postfix = str(localized_property.get("postfix") or english_property.get("postfix") or "").strip()
            if contract["upgrade_type"] == "multiply_base":
                bonus = _format_ability_stat_value(bonus, contract, "%")
            elif contract["upgrade_type"] == "multiply_scale":
                bonus = _format_ability_stat_value(f"×{bonus}", contract, "")
            else:
                bonus = _format_ability_stat_value(bonus, contract, postfix)
            if (
                not _is_user_facing_stat_label(label, property_key)
                or not bonus
            ):
                continue
            is_multiplier = contract["upgrade_type"] == "multiply_scale"
            sign = "" if is_multiplier or bonus.startswith(("+", "-")) else "+"
            display_label = (
                f"{label} · масштабирование ({contract['scaling'].get('label')})"
                if contract["type"] in {"scale", "scale_multiplier"}
                and contract["scaling"]
                and contract["scaling"].get("label")
                else f"{label} · коэффициент масштабирования"
                if contract["type"] in {"scale", "scale_multiplier"}
                else label
            )
            stats.append(
                {
                    "label": display_label,
                    "value": f"{sign}{bonus}",
                    **contract,
                }
            )
    return stats[:32]


def _ability_stats_pending(
    english_ability: dict[str, Any] | None,
    localized_ability: dict[str, Any] | None,
) -> bool:
    """Report unknown/partial supported base stats without retrying non-stat abilities."""
    if not isinstance(english_ability, dict):
        return True
    english_properties = english_ability.get("properties")
    if not isinstance(english_properties, dict):
        return True
    localized_properties = (
        localized_ability.get("properties")
        if isinstance(localized_ability, dict)
        and isinstance(localized_ability.get("properties"), dict)
        else {}
    )
    for property_key, english_property in english_properties.items():
        if not isinstance(english_property, dict):
            continue
        english_label = str(english_property.get("label") or "").strip()
        if (
            not _is_user_facing_stat_label(english_label, property_key)
        ):
            continue
        english_value = str(english_property.get("value") or "").strip()
        if not _is_valid_base_stat_value(property_key, english_value, english_property):
            continue
        localized_property = localized_properties.get(property_key)
        if not isinstance(localized_property, dict):
            return True
        localized_label = str(localized_property.get("label") or "").strip()
        value = str(localized_property.get("value") or english_value).strip()
        if (
            not _is_user_facing_stat_label(localized_label, property_key)
            or not _has_nonzero_numeric_stat_value(value)
        ):
            return True
    source_upgrades = english_ability.get("upgrades")
    if not isinstance(source_upgrades, list):
        source_upgrades = []
    for tier_upgrade in source_upgrades:
        if not isinstance(tier_upgrade, dict):
            continue
        property_upgrades = tier_upgrade.get("property_upgrades")
        if not isinstance(property_upgrades, list):
            property_upgrades = []
        for property_upgrade in property_upgrades:
            if not isinstance(property_upgrade, dict):
                continue
            property_key = str(property_upgrade.get("name") or "")
            english_property = english_properties.get(property_key)
            bonus = str(property_upgrade.get("bonus") or "").strip()
            if not isinstance(english_property, dict) or not _NUMERIC_STAT_VALUE_RE.fullmatch(bonus):
                continue
            if not _is_user_facing_stat_label(
                str(english_property.get("label") or ""),
                property_key,
            ):
                continue
            contract = _ability_stat_contract(
                property_key,
                english_property,
                tier=1,
                upgrade=property_upgrade,
            )
            localized_property = localized_properties.get(property_key)
            if (
                contract["upgrade_type"] is None
                or not isinstance(localized_property, dict)
                or not _is_user_facing_stat_label(
                    str(localized_property.get("label") or ""),
                    property_key,
                )
            ):
                return True
    return False


def _is_user_facing_stat_label(
    label: str,
    property_key: Any,
) -> bool:
    value = label.strip()
    key = str(property_key or "").strip()
    if not value or not any(character.isalpha() for character in value):
        return False
    if re.search(r"[_{}]", value):
        return False
    if re.search(r"[a-z][A-Z]", value):
        return False
    key_is_identifier = "_" in key or bool(re.search(r"[a-z][A-Z]", key))
    if value.casefold() == key.casefold() and key_is_identifier:
        return False
    return True


def _has_nonzero_numeric_stat_value(value: str) -> bool:
    if not value or not _NUMERIC_STAT_VALUE_RE.fullmatch(value):
        return False
    numeric_parts = re.findall(r"[+-]?\d+(?:[.,]\d+)?", value)
    return bool(numeric_parts) and any(
        float(part.replace(",", ".")) != 0 for part in numeric_parts
    )


def _merge_hero_abilities(target: dict[str, Any], abilities: Any) -> None:
    current = target.setdefault("abilities", {})
    if not isinstance(current, dict) or not isinstance(abilities, dict):
        return
    for alias, ability in abilities.items():
        if not isinstance(ability, dict):
            continue
        prior = current.get(alias)
        prior_alias = alias if isinstance(prior, dict) else None
        if prior is None:
            ability_slug = str(ability.get("slug") or "").strip().casefold()
            if ability_slug:
                prior_alias = next(
                    (
                        str(key)
                        for key, value in current.items()
                        if isinstance(value, dict)
                        and str(value.get("slug") or "").strip().casefold() == ability_slug
                    ),
                    None,
                )
                prior = current.get(prior_alias) if prior_alias is not None else None
        merged = dict(prior) if isinstance(prior, dict) else {}
        legacy_aliases = merged.get("aliases") or []
        if isinstance(legacy_aliases, str):
            legacy_aliases = [legacy_aliases]
        if prior_alias and prior_alias != alias:
            previous_name = str(merged.get("name") or prior_alias).strip()
            if previous_name and previous_name.casefold() != str(ability.get("name") or "").strip().casefold():
                legacy_aliases = [*legacy_aliases, previous_name]
        for field in (
            "id",
            "slug",
            "name",
            "display_name",
            "description",
            "description_requires_translation",
            "russian_metadata_available",
            "icon_url",
            "stats",
            "stats_pending",
            "patch_only",
        ):
            if ability.get(field) not in (None, ""):
                merged[field] = ability[field]
        if legacy_aliases:
            merged["aliases"] = list(dict.fromkeys(
                value for value in legacy_aliases if isinstance(value, str) and value.strip()
            ))
        merged["icon_url"] = merged.get("icon_url") or ability.get("icon_url")
        if prior_alias and prior_alias != alias:
            current.pop(prior_alias, None)
        current[alias] = merged


async def _fetch_deadlock_asset_catalog(
    client: httpx.AsyncClient,
    *,
    previous_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    (
        hero_response,
        item_response,
        supplemental_heroes_result,
        supplemental_items_result,
        localized_supplemental_heroes_result,
        localized_supplemental_items_result,
    ) = await asyncio.gather(
        client.get(DEADLOCK_HERO_INDEX_URL),
        client.get(DEADLOCK_ITEM_INDEX_URL),
        client.get(
            DEADLOCK_ASSET_HERO_INDEX_URL,
            params={"language": "english"},
            headers={"User-Agent": "OldSparky/1.0 (https://old-sparky.com)"},
        ),
        client.get(
            DEADLOCK_ASSET_ITEM_INDEX_URL,
            params={"language": "english"},
            headers={"User-Agent": "OldSparky/1.0 (https://old-sparky.com)"},
        ),
        client.get(
            DEADLOCK_ASSET_HERO_INDEX_URL,
            params={"language": "russian"},
            headers={"User-Agent": "OldSparky/1.0 (https://old-sparky.com)"},
        ),
        client.get(
            DEADLOCK_ASSET_ITEM_INDEX_URL,
            params={"language": "russian"},
            headers={"User-Agent": "OldSparky/1.0 (https://old-sparky.com)"},
        ),
        return_exceptions=True,
    )
    primary_hero_payload: dict[str, Any] | None = None
    primary_item_payload: dict[str, Any] | None = None
    for source, result, key in (
        ("heroes", hero_response, "heroes"),
        ("items", item_response, "items"),
    ):
        if isinstance(result, Exception):
            logger.warning("deadlock_asset_refresh_failed source=legacy-%s", source)
            continue
        try:
            result.raise_for_status()
            decoded = result.json()
            if not isinstance(decoded, dict) or not isinstance(decoded.get(key), list):
                logger.warning("deadlock_asset_refresh_failed source=legacy-%s invalid-payload", source)
                continue
            if source == "heroes":
                primary_hero_payload = decoded
            else:
                primary_item_payload = decoded
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=legacy-%s", source)
    rank_result, icon_result = await asyncio.gather(
        client.get(DEADLOCK_RANK_INDEX_URL),
        client.get(DEADLOCK_ICON_INDEX_URL),
        return_exceptions=True,
    )
    rank_payload: list[dict[str, Any]] = []
    if isinstance(rank_result, Exception):
        logger.warning("deadlock_asset_refresh_failed source=ranks")
    else:
        try:
            rank_result.raise_for_status()
            decoded_rank_payload = rank_result.json()
            if isinstance(decoded_rank_payload, list):
                rank_payload = decoded_rank_payload
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=ranks")
    icon_payload: dict[str, Any] | None = None
    if isinstance(icon_result, Exception):
        logger.warning("deadlock_asset_refresh_failed source=icons")
    else:
        try:
            icon_result.raise_for_status()
            decoded_icon_payload = icon_result.json()
            if isinstance(decoded_icon_payload, dict):
                icon_payload = decoded_icon_payload
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=icons")
    supplemental_heroes: list[dict[str, Any]] | None = None
    supplemental_items: list[dict[str, Any]] | None = None
    if isinstance(supplemental_heroes_result, Exception):
        logger.warning("deadlock_asset_refresh_failed source=asset-heroes")
    else:
        try:
            supplemental_heroes_result.raise_for_status()
            decoded_heroes = supplemental_heroes_result.json()
            if isinstance(decoded_heroes, list) and decoded_heroes:
                supplemental_heroes = decoded_heroes
            else:
                logger.warning("deadlock_asset_refresh_failed source=asset-heroes invalid-payload")
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=asset-heroes")
    if isinstance(supplemental_items_result, Exception):
        logger.warning("deadlock_asset_refresh_failed source=asset-items")
    else:
        try:
            supplemental_items_result.raise_for_status()
            decoded_items = supplemental_items_result.json()
            if isinstance(decoded_items, list) and decoded_items:
                supplemental_items = decoded_items
            else:
                logger.warning("deadlock_asset_refresh_failed source=asset-items invalid-payload")
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=asset-items")
    localized_supplemental_heroes: list[dict[str, Any]] | None = None
    localized_supplemental_items: list[dict[str, Any]] | None = None
    if isinstance(localized_supplemental_heroes_result, Exception):
        logger.warning("deadlock_asset_refresh_failed source=asset-heroes-locale")
    else:
        try:
            localized_supplemental_heroes_result.raise_for_status()
            decoded_heroes = localized_supplemental_heroes_result.json()
            if isinstance(decoded_heroes, list) and decoded_heroes:
                localized_supplemental_heroes = decoded_heroes
            else:
                logger.warning("deadlock_asset_refresh_failed source=asset-heroes-locale invalid-payload")
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=asset-heroes-locale")
    if isinstance(localized_supplemental_items_result, Exception):
        logger.warning("deadlock_asset_refresh_failed source=asset-items-locale")
    else:
        try:
            localized_supplemental_items_result.raise_for_status()
            decoded_items = localized_supplemental_items_result.json()
            if isinstance(decoded_items, list) and decoded_items:
                localized_supplemental_items = decoded_items
            else:
                logger.warning("deadlock_asset_refresh_failed source=asset-items-locale invalid-payload")
        except Exception:  # noqa: BLE001
            logger.warning("deadlock_asset_refresh_failed source=asset-items-locale")
    legacy_primary_available = (
        primary_hero_payload is not None and primary_item_payload is not None
    )
    if not legacy_primary_available and not (
        supplemental_heroes is not None and supplemental_items is not None
    ):
        if previous_catalog is not None:
            logger.warning("deadlock_asset_refresh_failed source=community-fallback unavailable; retaining-last-good")
            return previous_catalog
        raise ValueError("Deadlock hero/item catalogs are unavailable from all sources")
    catalog = _build_asset_catalog(
        primary_hero_payload or {"heroes": []},
        primary_item_payload or {"items": []},
        rank_payload,
        supplemental_hero_payload=supplemental_heroes,
        supplemental_item_payload=supplemental_items,
        localized_supplemental_hero_payload=localized_supplemental_heroes,
        localized_supplemental_item_payload=localized_supplemental_items,
        icon_payload=icon_payload,
        previous_catalog=previous_catalog,
    )
    for item_name, item in _supplemental_shop_items(supplemental_items).items():
        catalog["items"].setdefault(item_name, item)
    if primary_item_payload is None and previous_catalog is not None:
        for item_name, item in (previous_catalog.get("items") or {}).items():
            catalog["items"].setdefault(item_name, item)
    return catalog


async def _cached_deadlock_asset_catalog() -> dict[str, Any] | None:
    cache = redis_client()
    try:
        catalog = await _read_json(cache, PATCH_ASSET_CATALOG_KEY)
        if catalog is None:
            catalog = await _read_json(cache, PATCH_ASSET_CATALOG_STALE_KEY)
    except Exception:  # noqa: BLE001
        return None
    finally:
        await cache.aclose()
    return catalog


async def get_deadlock_asset_catalog() -> dict[str, Any]:
    catalog = await _cached_deadlock_asset_catalog()
    if catalog is None:
        await refresh_home_content(force=True)
        catalog = await _cached_deadlock_asset_catalog()
    return catalog or {"heroes": {}, "items": {}, "ranks": {}, "objectives": {}}


# These catalog additions use source slugs as public Draft IDs. Preserve
# them when the live catalog is unavailable and only bundled images remain.
_FALLBACK_DRAFT_IDS = {
    "Deadman Danny": "deadpack",
    "Nurse Harrow": "nurse",
    "Rat King": "ratking",
    "Solomon": "chessmaster",
    "Violet": "artist",
}
_FALLBACK_HEROES = sorted([*POOL_LIST, *_FALLBACK_DRAFT_IDS], key=str.casefold)


async def get_supported_deadlock_hero_names() -> set[str]:
    catalog = await _cached_deadlock_asset_catalog()
    source_names = {
        str(hero.get("name") or "").strip()
        for hero in ((catalog or {}).get("heroes") or {}).values()
        if isinstance(hero, dict) and str(hero.get("name") or "").strip()
    }
    # The editor retains bundled choices during partial catalog refreshes.
    return source_names.union(_FALLBACK_HEROES)


def public_deadlock_game_assets(catalog: dict[str, Any]) -> dict[str, Any]:
    unique_heroes: dict[str, str] = {}
    for hero in (catalog.get("heroes") or {}).values():
        if not isinstance(hero, dict):
            continue
        name = str(hero.get("name") or "").strip()
        if name:
            unique_heroes[name.casefold()] = name
    hero_names = sorted(unique_heroes.values(), key=str.casefold) or _FALLBACK_HEROES
    heroes_by_name = {
        str(hero.get("name") or "").casefold(): hero
        for hero in (catalog.get("heroes") or {}).values()
        if isinstance(hero, dict) and hero.get("name")
    }
    ranks = catalog.get("ranks") if isinstance(catalog.get("ranks"), dict) else {}
    return {
        "heroes": [
            {
                "name": name,
                "draft_id": _public_draft_hero_id(name, catalog),
                "image_url": _public_hero_image_url(heroes_by_name.get(name.casefold()), name),
                "image_candidates": _hero_image_candidates(
                    heroes_by_name.get(name.casefold())
                ),
                "source_available": bool(
                    name.casefold() in unique_heroes
                    and _public_hero_image_url(heroes_by_name.get(name.casefold()), name)
                    != "/assets/heroes/placeholder.svg"
                ),
            }
            for name in hero_names
        ],
        "ranks": [
            {
                "name": name,
                "image_url": f"/api/v1/content/game-assets/ranks/{quote(name, safe='')}.webp",
                "source_available": name.casefold() in ranks,
            }
            for name in RANKS
        ],
    }


def _public_draft_hero_id(name: str, catalog: dict[str, Any]) -> str:
    normalized_name = name.casefold().strip()
    legacy_names = {hero.casefold(): hero for hero in POOL_LIST}
    legacy_name = legacy_names.get(normalized_name)
    source_hero = next(
        (
            hero
            for hero in (catalog.get("heroes") or {}).values()
            if isinstance(hero, dict) and str(hero.get("name") or "").casefold() == normalized_name
        ),
        {},
    )
    source_slug = str(source_hero.get("slug") or "").strip().casefold()
    if source_slug.startswith("hero_"):
        source_slug = source_slug.removeprefix("hero_")
    candidate = source_slug if not legacy_name else legacy_name.casefold()
    if not candidate:
        candidate = _FALLBACK_DRAFT_IDS.get(name, normalized_name)
    candidate = candidate.replace("&", " and ")
    candidate = re.sub(r"[^a-z0-9]+", "-", candidate).strip("-")
    return candidate[:64] if candidate else "hero"


def resolve_deadlock_hero_image(catalog: dict[str, Any], hero_name: str) -> str | None:
    heroes = catalog.get("heroes") or {}
    normalized = hero_name.strip().casefold()
    hero = heroes.get(normalized)
    if not isinstance(hero, dict):
        hero = next(
            (
                value
                for value in heroes.values()
                if isinstance(value, dict)
                and str(value.get("name") or "").casefold() == normalized
            ),
            None,
        )
    return _public_hero_image_url(hero, str((hero or {}).get("name") or hero_name))


def _public_hero_image_url(hero: dict[str, Any] | None, hero_name: str) -> str:
    """Use the validated current asset CDN, then a bundled legacy image, then placeholder."""
    if isinstance(hero, dict):
        candidates = _hero_image_candidates(hero)
        if candidates:
            return candidates[0]
    bundled = _bundled_hero_image_path(hero_name)
    if bundled is not None:
        return f"/assets/heroes/{bundled.name}"
    return "/assets/heroes/placeholder.svg"


def _bundled_hero_image_path(hero_name: str) -> Path | None:
    canonical_name = "The Doorman" if hero_name.casefold() == "doorman" else hero_name
    static_name = canonical_name.replace(" ", "_")
    static_path = (
        Path(__file__).resolve().parents[4]
        / "apps/platform_web/public/assets/heroes"
        / f"{static_name}.png"
    )
    return static_path if static_path.is_file() else None


def resolve_deadlock_rank_image(catalog: dict[str, Any], rank_name: str) -> str | None:
    rank = (catalog.get("ranks") or {}).get(rank_name.strip().casefold())
    return str((rank or {}).get("icon_url") or "").strip() or None


def _structure_patch_detail(raw: dict[str, Any], catalog: dict[str, Any]) -> dict[str, Any]:
    hero_catalog = catalog.get("heroes") if isinstance(catalog.get("heroes"), dict) else catalog
    item_catalog = catalog.get("items") if isinstance(catalog.get("items"), dict) else {}
    objective_catalog = (
        catalog.get("objectives")
        if isinstance(catalog.get("objectives"), dict)
        else {}
    )
    hero_sections: dict[str, dict[str, Any]] = {}
    item_sections: dict[str, dict[str, Any]] = {}
    objective_sections: dict[str, dict[str, Any]] = {}
    general_changes: list[str] = []
    hero_aliases = sorted(hero_catalog, key=len, reverse=True)
    item_aliases = sorted(item_catalog, key=len, reverse=True)
    current_scope: str | None = None

    for line in _patch_lines(str(raw.get("content") or "")):
        scope_heading = _patch_scope_heading(line)
        if scope_heading is not None:
            current_scope = scope_heading
            continue
        lowered = line.lower()
        matched_item_alias = next(
            (alias for alias in item_aliases if lowered.startswith(f"{alias}:")),
            None,
        )
        if matched_item_alias is not None:
            item = item_catalog[matched_item_alias]
            item_key = str(item.get("slug") or item.get("name") or matched_item_alias)
            section = item_sections.setdefault(
                item_key,
                {
                    "kind": "item",
                    "title": str(item.get("name") or matched_item_alias.title()),
                    "hero_name": None,
                    "item_name": str(item.get("name") or matched_item_alias.title()),
                    "item_category": str(item.get("category") or ""),
                    "_item_cost": item.get("cost"),
                    "item_icon_url": item.get("icon_url"),
                    "changes": [],
                    "abilities": [],
                },
            )
            section["changes"].extend(_change_chunks(line.split(":", 1)[1]))
            continue

        matched_hero_alias = next(
            (alias for alias in hero_aliases if lowered.startswith(f"{alias}:")),
            None,
        )
        if matched_hero_alias is not None:
            hero = hero_catalog[matched_hero_alias]
            hero_key = str(hero.get("slug") or hero.get("name") or matched_hero_alias)
            section = hero_sections.setdefault(
                hero_key,
                {
                    "kind": "hero",
                    "title": str(hero.get("name") or matched_hero_alias.title()),
                    "hero_name": str(hero.get("name") or matched_hero_alias.title()),
                    "hero_display_name": hero.get("display_name"),
                    "hero_image_url": _public_hero_image_url(
                        hero,
                        str(hero.get("name") or matched_hero_alias.title()),
                    ),
                    "hero_image_candidates": _hero_image_candidates(hero),
                    "hero_description": hero.get("description"),
                    "changes": [],
                    "abilities": [],
                    "_ability_map": {},
                },
            )
            change = line.split(":", 1)[1].strip()
            ability_map = section["_ability_map"]
            abilities = hero.get("abilities") or {}
            matched_ability = next(
                (
                    name
                    for name in sorted(abilities, key=len, reverse=True)
                    if change[:len(name)].casefold() == name.casefold()
                    and (len(change) == len(name) or change[len(name)] in " \t:-–—")
                ),
                None,
            )
            if matched_ability is None:
                section["changes"].extend(_change_chunks(change))
                continue
            ability = abilities[matched_ability]
            ability_section = ability_map.get(matched_ability)
            if ability_section is None:
                ability_section = {
                    "name": ability["name"],
                    "display_name": ability.get("display_name"),
                    "description": ability.get("description"),
                    "icon_url": ability.get("icon_url"),
                    "changes": [],
                }
                ability_map[matched_ability] = ability_section
                section["abilities"].append(ability_section)
            ability_section["changes"].extend(
                _change_chunks(_strip_named_change_prefix(change, str(ability["name"])))
            )
            continue

        objective_key: str | None = None
        objective_change = line
        if current_scope == "objective":
            objective_key = _objective_scope_key(line)
        else:
            objective_match = _objective_prefix_match(line)
            if objective_match is not None:
                objective_key, matched_objective_alias = objective_match
                objective_change = _strip_objective_prefix(line, matched_objective_alias)
        if objective_key is None:
            general_changes.extend(_change_chunks(line))
            continue
        definition = OBJECTIVE_DEFINITIONS[objective_key]
        objective = objective_catalog.get(objective_key)
        objective_icon_url = (
            str(objective.get("icon_url") or "").strip() or None
            if isinstance(objective, dict)
            else None
        )
        section = objective_sections.setdefault(
            objective_key,
            {
                "kind": "objective",
                "title": definition["title"],
                "objective_key": objective_key,
                "objective_icon_url": objective_icon_url,
                "changes": [],
                "abilities": [],
            },
        )
        section["changes"].extend(_change_chunks(objective_change))

    sections: list[dict[str, Any]] = []
    if general_changes:
        sections.append(
            {
                "kind": "general",
                "title": "Общие изменения",
                "hero_name": None,
                "changes": general_changes,
                "abilities": [],
            }
        )
    for objective_key in OBJECTIVE_DEFINITIONS:
        section = objective_sections.get(objective_key)
        if section is not None:
            sections.append(section)
    category_order = {"weapon": 0, "vitality": 1, "spirit": 2}
    sorted_item_sections = sorted(
        item_sections.values(),
        key=lambda section: (
            category_order.get(str(section.get("item_category")), 3),
            section.get("_item_cost") if isinstance(section.get("_item_cost"), (int, float)) else float("inf"),
            str(section.get("title") or "").casefold(),
        ),
    )
    for section in sorted_item_sections:
        section.pop("_item_cost", None)
        sections.append(section)
    for section in hero_sections.values():
        section.pop("_ability_map", None)
        sections.append(section)
    _apply_patch_change_groups(sections, raw.get("change_group_sources"))
    _apply_patch_change_headings(sections, raw.get("change_heading_sources"))
    _apply_patch_change_lists(sections, raw.get("change_list_sources"))
    return {
        **{
            key: value
            for key, value in raw.items()
            if key not in {
                "change_group_sources",
                "change_heading_sources",
                "change_list_sources",
            }
        },
        "sections": sections,
    }


async def _fetch_steam_patches(client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    response = await client.get(
        STEAM_NEWS_URL,
        params={
            "appid": DEADLOCK_APP_ID,
            "count": 20,
            "maxlength": 0,
            "format": "json",
        },
    )
    response.raise_for_status()
    content_length = (
        response.headers.get("Content-Length")
        if hasattr(response, "headers")
        else None
    )
    if (
        content_length
        and content_length.isdigit()
        and int(content_length) > STEAM_NEWS_RESPONSE_MAX_BYTES
    ):
        raise ValueError("Steam News response exceeded the byte limit.")
    response_content = getattr(response, "content", b"")
    if (
        isinstance(response_content, (bytes, bytearray))
        and len(response_content) > STEAM_NEWS_RESPONSE_MAX_BYTES
    ):
        raise ValueError("Steam News response exceeded the byte limit.")
    items = response.json().get("appnews", {}).get("newsitems", [])
    patches_by_id: dict[str, dict[str, Any]] = {}
    details: dict[str, dict[str, Any]] = {}
    for item in items:
        if not _is_official_deadlock_announcement(item):
            continue
        patch_id = str(item.get("gid") or "").strip()
        title = str(item.get("title") or "").strip()
        if not patch_id.isdigit() or not title:
            continue
        if patch_id in patches_by_id:
            continue
        content = _plain_text(str(item.get("contents") or ""), max_length=30000)
        published_at = _source_datetime(item.get("date"))
        url = _https_url(
            item.get("url") or "https://store.steampowered.com/news/app/1422450",
            host_suffixes=STEAM_NEWS_HOST_SUFFIXES,
        )
        patches_by_id[patch_id] = {
            "id": patch_id,
            "title": title[:180],
            "excerpt": _excerpt(content),
            "published_at": published_at.isoformat(),
            "url": url,
        }
        details[patch_id] = {
            "id": patch_id,
            "title": title[:180],
            "published_at": published_at.isoformat(),
            "url": url,
            "content": content,
            "change_group_sources": _extract_patch_change_group_sources(
                str(item.get("contents") or "")
            ),
            "change_heading_sources": _extract_patch_heading_sources(
                str(item.get("contents") or "")
            ),
            "change_list_sources": _extract_patch_list_sources(
                str(item.get("contents") or "")
            ),
        }
    patches = sorted(
        patches_by_id.values(),
        key=lambda patch: _source_datetime(patch["published_at"]),
        reverse=True,
    )[:HOME_PATCH_LIMIT]
    if not patches:
        raise ValueError("Steam News did not contain a valid Deadlock patch note.")
    return patches, {patch["id"]: details[patch["id"]] for patch in patches}


async def _fetch_youtube_videos(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    feed_response, videos_response = await asyncio.gather(
        client.get(YOUTUBE_FEED_URL),
        client.get(
            YOUTUBE_VIDEOS_URL,
            headers={
                "Cookie": "SOCS=CAI",
                "User-Agent": "Mozilla/5.0 (compatible; OldSparkyArena/1.0)",
            },
        ),
    )
    feed_response.raise_for_status()
    videos_response.raise_for_status()
    regular_video_ids = set(
        re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', videos_response.text)
    )
    if not regular_video_ids:
        raise ValueError("YouTube videos tab did not expose regular video identifiers.")
    root = ElementTree.fromstring(feed_response.content)
    atom = "{http://www.w3.org/2005/Atom}"
    yt = "{http://www.youtube.com/xml/schemas/2015}"
    media = "{http://search.yahoo.com/mrss/}"
    videos_by_id: dict[str, dict[str, Any]] = {}
    for entry in root.findall(f"{atom}entry"):
        video_id = (entry.findtext(f"{yt}videoId") or "").strip()
        title = (entry.findtext(f"{atom}title") or "").strip()
        published_at = (entry.findtext(f"{atom}published") or "").strip()
        if (
            not video_id
            or re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) is None
            or video_id in videos_by_id
            or video_id not in regular_video_ids
            or not title
            or not published_at
        ):
            continue
        published = _source_datetime(published_at)
        thumbnail = entry.find(f"{media}group/{media}thumbnail")
        thumbnail_url = (
            thumbnail.attrib.get("url")
            if thumbnail is not None
            else f"https://i3.ytimg.com/vi/{video_id}/hqdefault.jpg"
        )
        safe_thumbnail = _https_url(
            str(thumbnail_url),
            hosts=YOUTUBE_IMAGE_HOSTS,
        )
        videos_by_id[video_id] = {
            "id": video_id[:32],
            "title": title[:180],
            "published_at": published.isoformat(),
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "thumbnail_url": safe_thumbnail,
        }
    videos = sorted(
        videos_by_id.values(),
        key=lambda video: _source_datetime(video["published_at"]),
        reverse=True,
    )[:HOME_VIDEO_LIMIT]
    if not videos:
        raise ValueError("YouTube feed did not contain a regular channel video.")
    return videos


async def _read_json(client: Any, key: str) -> dict[str, Any] | None:
    raw_value = await client.get(key)
    if not raw_value:
        return None
    try:
        value = json.loads(raw_value)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def patch_sitemap_entries(patches: Any) -> list[dict[str, str]]:
    """Build the bounded sitemap projection from the current home patches."""

    if not isinstance(patches, list):
        return []
    entries: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for patch in patches:
        if len(entries) >= HOME_PATCH_LIMIT:
            break
        if not isinstance(patch, dict):
            continue
        patch_id = str(patch.get("id") or "").strip()
        if not patch_id.isdigit() or len(patch_id) > 32 or patch_id in seen_ids:
            continue
        try:
            published_at = _source_datetime(patch.get("published_at"))
        except (TypeError, ValueError):
            continue
        seen_ids.add(patch_id)
        entries.append({"id": patch_id, "published_at": published_at.isoformat()})
    return entries


def _decode_patch_sitemap_index(raw_value: Any) -> list[dict[str, str]] | None:
    if raw_value is None:
        return None
    try:
        value = json.loads(raw_value)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list):
        return None
    return patch_sitemap_entries(value)


async def read_patch_sitemap_index() -> list[dict[str, str]]:
    """Read only the ready sitemap projection; never trigger a content refresh."""

    cache = redis_client()
    try:
        index = _decode_patch_sitemap_index(await cache.get(PATCH_SITEMAP_INDEX_KEY))
        if index is not None:
            return index
        for home_key in (HOME_CONTENT_KEY, HOME_CONTENT_STALE_KEY):
            payload = await _read_json(cache, home_key)
            if payload is None or not isinstance(payload.get("patches"), list):
                continue
            return patch_sitemap_entries(payload["patches"])
        return []
    except Exception:  # noqa: BLE001
        logger.warning("patch_sitemap_index_read_failed")
        return []
    finally:
        await cache.aclose()


async def publish_patch_sitemap_index(patches: Any) -> bool:
    """Replace the current bounded projection without deleting its prior value."""

    entries = patch_sitemap_entries(patches)
    if not entries:
        return False
    cache = redis_client()
    try:
        await cache.set(
            PATCH_SITEMAP_INDEX_KEY,
            json.dumps(entries, ensure_ascii=False, separators=(",", ":")),
        )
        return True
    except Exception:  # noqa: BLE001
        logger.warning("patch_sitemap_index_write_failed")
        return False
    finally:
        await cache.aclose()


async def refresh_home_content(*, force: bool = False) -> dict[str, Any]:
    settings = get_settings()
    cache = redis_client()
    lock_token = token_urlsafe(24)
    acquired = False
    try:
        if not force:
            cached = await _read_json(cache, HOME_CONTENT_KEY)
            if cached is not None:
                return cached
        stale = await _read_json(cache, HOME_CONTENT_STALE_KEY)
        acquired = bool(
            await cache.set(
                HOME_CONTENT_LOCK_KEY,
                lock_token,
                nx=True,
                ex=REFRESH_LOCK_SECONDS,
            )
        )
        if not acquired:
            if stale is not None:
                return stale
            await asyncio.sleep(0.2)
            return await _read_json(cache, HOME_CONTENT_KEY) or _empty_home_content()

        asset_catalog = await _read_json(cache, PATCH_ASSET_CATALOG_KEY)
        timeout = httpx.Timeout(settings.platform_external_content_timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            steam_result, youtube_result = await asyncio.gather(
                _fetch_steam_patches(client),
                _fetch_youtube_videos(client),
                return_exceptions=True,
            )
            stale_patch_ids = {str(patch.get("id") or "") for patch in (stale or {}).get("patches") or []}
            has_new_patch = (
                not isinstance(steam_result, Exception)
                and any(str(patch.get("id") or "") not in stale_patch_ids for patch in steam_result[0])
            )
            asset_result = asset_catalog
            if asset_catalog is None or has_new_patch:
                try:
                    asset_result = await _fetch_deadlock_asset_catalog(
                        client,
                        previous_catalog=asset_catalog,
                    )
                except Exception as error:  # noqa: BLE001
                    asset_result = error
            if has_new_patch and isinstance(asset_result, Exception):
                logger.warning(
                    "home_content_refresh_deferred source=deadlock-assets error=%s",
                    type(asset_result).__name__,
                )
                steam_result = ValueError("New patch asset catalog is unavailable.")

        stale_patches = list((stale or {}).get("patches") or [])
        stale_videos = list((stale or {}).get("videos") or [])
        patch_details: dict[str, dict[str, Any]] = {}
        if isinstance(steam_result, Exception):
            logger.warning("home_content_refresh_failed source=steam error=%s", type(steam_result).__name__)
            patches = stale_patches
        else:
            patches, raw_patch_details = steam_result
            resolved_catalog = asset_catalog if isinstance(asset_catalog, dict) else {}
            if not isinstance(asset_result, Exception):
                resolved_catalog = asset_result
            patch_details = {
                patch_id: _structure_patch_detail(detail, resolved_catalog)
                for patch_id, detail in raw_patch_details.items()
            }
        if isinstance(youtube_result, Exception):
            logger.warning("home_content_refresh_failed source=youtube error=%s", type(youtube_result).__name__)
            videos = stale_videos
        else:
            videos = youtube_result
        payload = {
            "patches": patches,
            "videos": videos,
            "generated_at": datetime.now(UTC).isoformat(),
            "patches_available": not isinstance(steam_result, Exception),
            "videos_available": not isinstance(youtube_result, Exception),
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        async with cache.pipeline(transaction=True) as pipeline:
            pipeline.set(HOME_CONTENT_KEY, encoded, ex=settings.platform_home_content_cache_seconds)
            pipeline.set(HOME_CONTENT_STALE_KEY, encoded, ex=settings.platform_home_content_stale_seconds)
            if (asset_catalog is None or has_new_patch) and not isinstance(asset_result, Exception):
                encoded_asset_catalog = json.dumps(
                    asset_result,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                pipeline.set(
                    PATCH_ASSET_CATALOG_KEY,
                    encoded_asset_catalog,
                    ex=PATCH_ASSET_CATALOG_TTL_SECONDS,
                )
                pipeline.set(
                    PATCH_ASSET_CATALOG_STALE_KEY,
                    encoded_asset_catalog,
                    ex=PATCH_ASSET_CATALOG_STALE_TTL_SECONDS,
                )
            for patch_id, content in patch_details.items():
                pipeline.set(
                    PATCH_DETAIL_KEY_PREFIX + patch_id,
                    json.dumps(content, ensure_ascii=False, separators=(",", ":")),
                    ex=PATCH_DETAIL_TTL_SECONDS,
                )
            await pipeline.execute()
        return payload
    finally:
        if acquired:
            await cache.eval(
                LOCK_RELEASE_SCRIPT,
                1,
                HOME_CONTENT_LOCK_KEY,
                lock_token,
            )
        await cache.aclose()


async def get_patch_detail(patch_id: str) -> dict[str, Any] | None:
    cache = redis_client()
    try:
        content = await cache.get(PATCH_DETAIL_KEY_PREFIX + patch_id)
    finally:
        await cache.aclose()
    if content:
        try:
            decoded = json.loads(content)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            return decoded
    await refresh_home_content(force=True)
    cache = redis_client()
    try:
        content = await cache.get(PATCH_DETAIL_KEY_PREFIX + patch_id)
        if not content:
            return None
        try:
            decoded = json.loads(content)
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else None
    finally:
        await cache.aclose()


def _empty_home_content() -> dict[str, Any]:
    return {
        "patches": [],
        "videos": [],
        "generated_at": datetime.now(UTC).isoformat(),
        "patches_available": False,
        "videos_available": False,
    }
