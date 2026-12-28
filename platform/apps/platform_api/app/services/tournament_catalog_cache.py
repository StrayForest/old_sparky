"""Short-lived Redis response cache for the anonymous tournament catalog."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
import logging
import secrets
from time import perf_counter
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.performance import record_redis_read_model_event
from python_packages.platform_infra.redis import redis_client

logger = logging.getLogger(__name__)

PUBLIC_TOURNAMENT_LIST_CACHE_KEY_PREFIX = "platform:tournament:list:v1"
PUBLIC_TOURNAMENT_LIST_CACHE_TTL_SECONDS = 5
_RESERVATION_PREFIX = b"filling:"
_RESERVATION_SECONDS = 2
_LOOKUP_TIMEOUT_SECONDS = 0.5
_WRITE_TIMEOUT_SECONDS = 0.1
_REDIS_UNAVAILABLE = (RedisError, OSError, asyncio.TimeoutError)

# Use the response key itself so deletion or expiry also invalidates a builder.
# A late writer must never replace a new owner's reservation or response.
_COMPARE_REPLACE = """
if redis.call("GET", KEYS[1]) ~= ARGV[1] then return 0 end
if not ARGV[2] then return redis.call("DEL", KEYS[1]) end
redis.call("SET", KEYS[1], ARGV[2], "EX", ARGV[3])
return 1
"""


@dataclass(frozen=True, slots=True)
class PublicTournamentListCacheEntry:
    body: bytes
    limit: int
    has_more: bool
    next_cursor: str | None


def public_tournament_list_cache_key(
    *,
    search: str | None,
    rank: list[str],
    open_registration: bool,
    status_filter: str | None,
    participants_sort: str | None,
    date_sort: str | None,
    limit: int,
    cursor: str | None,
) -> str:
    """Return a privacy-safe key for one public query representation."""

    identity = {
        "search": (search or "").strip().lower(),
        "rank": sorted(str(item).strip().lower() for item in rank if str(item).strip()),
        "open_registration": bool(open_registration),
        "status": status_filter or "",
        "participants_sort": participants_sort or "",
        "date_sort": date_sort or "",
        "limit": int(limit),
        "cursor": cursor or "",
    }
    digest = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    return f"{PUBLIC_TOURNAMENT_LIST_CACHE_KEY_PREFIX}:{digest}"


def _cache_enabled() -> bool:
    # Test databases intentionally exercise authoritative SQL and must not
    # leak a response between isolated test cases. Development and production
    # retain the same Redis-backed behavior.
    return get_settings().platform_environment.strip().lower() != "test"


def _decode_entry(raw: bytes | str | None) -> PublicTournamentListCacheEntry | None:
    if raw is None:
        return None
    try:
        value: Any = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        if not isinstance(value, dict) or value.get("v") != 1:
            return None
        items = value.get("items")
        limit = value.get("limit")
        has_more = value.get("has_more")
        next_cursor = value.get("next_cursor")
        if (
            not isinstance(items, list)
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or not isinstance(has_more, bool)
            or (next_cursor is not None and not isinstance(next_cursor, str))
        ):
            return None
        body = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return PublicTournamentListCacheEntry(
            body=body,
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
        )
    except (TypeError, ValueError, UnicodeError):
        return None


async def _lookup_or_reserve(
    client: Redis, key: str, token: bytes
) -> tuple[PublicTournamentListCacheEntry | None, str]:
    delay = 0.005
    waited = False
    while True:
        raw = await client.get(key)
        if raw is None:
            if await client.set(key, token, ex=_RESERVATION_SECONDS, nx=True):
                return None, "miss"
            # Another worker filled or reserved the key after our GET.
            continue
        if raw.startswith(_RESERVATION_PREFIX):
            waited = True
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.04)
            continue
        entry = _decode_entry(raw)
        if entry is not None:
            return entry, "coalesced" if waited else "hit"
        # Replace a corrupt envelope only if it is still the value we saw.
        if await client.eval(_COMPARE_REPLACE, 1, key, raw, token, _RESERVATION_SECONDS):
            return None, "miss"


async def _finish_reservation(
    client: Redis, key: str, token: bytes, entry: PublicTournamentListCacheEntry | None
) -> None:
    started_at = perf_counter()
    args = ()
    if entry is not None:
        value = json.dumps(
            {
                "v": 1,
                "items": json.loads(entry.body),
                "limit": entry.limit,
                "has_more": entry.has_more,
                "next_cursor": entry.next_cursor,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        args = (value, PUBLIC_TOURNAMENT_LIST_CACHE_TTL_SECONDS)
    try:
        async with asyncio.timeout(_WRITE_TIMEOUT_SECONDS):
            replaced = await client.eval(_COMPARE_REPLACE, 1, key, token, *args)
        if entry is None:
            return
        outcome = "write" if replaced else "superseded"
    except _REDIS_UNAVAILABLE as exc:
        outcome = "error"
        logger.warning("Redis tournament list SET failed error=%s", type(exc).__name__)
    record_redis_read_model_event(
        model="tournament_list_cache",
        outcome=outcome,
        set_ms=(perf_counter() - started_at) * 1000,
        payload_bytes=len(entry.body) if entry is not None else 0,
    )


async def get_or_build_public_tournament_list(
    key: str, build: Callable[[], Awaitable[PublicTournamentListCacheEntry]]
) -> PublicTournamentListCacheEntry:
    """Share one cache fill across API workers before taking a DB connection."""

    if not _cache_enabled():
        return await build()

    started_at = perf_counter()
    client = redis_client(decode_responses=False, shared=True)
    token = _RESERVATION_PREFIX + secrets.token_hex(16).encode("ascii")
    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
            cached, outcome = await _lookup_or_reserve(client, key, token)
    except asyncio.CancelledError:
        # Cancellation may race the reply to SET NX.
        await _finish_reservation(client, key, token, None)
        raise
    except _REDIS_UNAVAILABLE as exc:
        record_redis_read_model_event(
            model="tournament_list_cache",
            outcome="wait_timeout" if isinstance(exc, TimeoutError) else "error",
            get_ms=(perf_counter() - started_at) * 1000,
        )
        # No proven lease. Never publish over a slow builder or retry a DB error.
        return await build()

    record_redis_read_model_event(
        model="tournament_list_cache",
        outcome=outcome,
        get_ms=(perf_counter() - started_at) * 1000,
        payload_bytes=len(cached.body) if cached is not None else 0,
    )
    if cached is not None:
        return cached
    try:
        entry = await build()
        await _finish_reservation(client, key, token, entry)
        return entry
    except BaseException:
        await _finish_reservation(client, key, token, None)
        raise
