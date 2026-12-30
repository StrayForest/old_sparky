from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import secrets
from time import perf_counter
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import JSON, bindparam, case, cast, func, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from apps.platform_api.app.api.schemas import (
    DeadlockProfileResponse,
    MediaDescriptorResponse,
    TournamentProfileResponse,
    TournamentScopedProfileResponse,
)
from apps.platform_api.app.services.deadlock_ready_profiles import (
    READY_USER_PROFILE_STATEMENT,
    ready_user_profile_params,
)
from apps.platform_api.app.services.media import (
    compatibility_media_url,
    media_descriptor_response,
    public_media_url,
)
from apps.platform_api.app.services.profile_workspace import profile_banner_fields, public_profile_contacts
from apps.platform_api.app.services.tournament_profile_access import PROFILE_READ_MODEL_KEY_PREFIX
from python_packages.platform_infra.db import release_db_connection, session_factory
from python_packages.platform_infra.media.repository import AssetDescriptor, VariantRecord
from python_packages.platform_infra.models import (
    DeadlockProfile,
    MediaAsset,
    MediaVariant,
    PlayerProfile,
)
from python_packages.platform_infra.performance import record_profile_read_model_event
from python_packages.platform_infra.redis import redis_client

logger = logging.getLogger(__name__)

PROFILE_READ_MODEL_LOCK_KEY_PREFIX = "platform:profile:read-model-lock:v1"
PROFILE_READ_MODEL_SAFETY_TTL_SECONDS = 7 * 24 * 60 * 60
PROFILE_READ_MODEL_NEGATIVE_TTL_SECONDS = 60
PROFILE_READ_MODEL_LOCK_TTL_MILLISECONDS = 5_000
PROFILE_READ_MODEL_LOCK_POLL_INTERVAL_SECONDS = 0.025
PROFILE_READ_MODEL_LOCK_MAX_WAIT_SECONDS = 0.25
PROFILE_READ_MODEL_NEGATIVE_SENTINEL = b"profile:none:v1"
_REDIS_UNAVAILABLE = (RedisError, OSError, asyncio.TimeoutError)

_SET_IF_NEWER_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if not current then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
local separator = string.find(current, '\\n', 1, true)
if not separator then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
local current_revision = tonumber(string.sub(current, 1, separator - 1))
local next_revision = tonumber(ARGV[1])
if not current_revision or current_revision <= next_revision then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
"""

_RELEASE_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True, slots=True)
class ProfileReadModel:
    revision: int
    payload: bytes


@dataclass(frozen=True, slots=True)
class ProfileReadModelEnvelope:
    revision: int
    payload: bytes


@dataclass(frozen=True, slots=True)
class TournamentProfileCard:
    """Only for the authorized builder. Even a NULL snapshot is resolved."""

    payload: bytes


@dataclass(frozen=True, slots=True)
class ProfileAvatarReadModel:
    """The small media projection needed by the authenticated SSR shell."""

    avatar_url: str | None
    avatar_media: MediaDescriptorResponse | None


def profile_read_model_key(user_id: str) -> str:
    return f"{PROFILE_READ_MODEL_KEY_PREFIX}:{user_id}"


def profile_read_model_lock_key(user_id: str) -> str:
    return f"{PROFILE_READ_MODEL_LOCK_KEY_PREFIX}:{user_id}"


def _encode_envelope(*, revision: int, payload: bytes) -> bytes:
    return f"{int(revision)}\n".encode("ascii") + payload


def _decode_envelope(raw: bytes | str | None) -> ProfileReadModelEnvelope | None:
    if raw is None:
        return None
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    revision_bytes, separator, payload = raw_bytes.partition(b"\n")
    if not separator:
        return None
    try:
        return ProfileReadModelEnvelope(revision=int(revision_bytes), payload=payload)
    except (TypeError, ValueError):
        return None


def profile_read_model_payload(raw: bytes | str | None) -> bytes | None:
    envelope = _decode_envelope(raw)
    if envelope is None or envelope.payload == PROFILE_READ_MODEL_NEGATIVE_SENTINEL:
        return None
    return envelope.payload


def profile_read_model_cached_revision(raw: bytes | str | None) -> int | None:
    envelope = _decode_envelope(raw)
    return envelope.revision if envelope is not None else None


def _cached_profile_read_model(
    raw: bytes | str | None,
) -> tuple[bool, bytes | None]:
    """Return whether Redis contains a usable positive or negative entry."""

    envelope = _decode_envelope(raw)
    if envelope is None:
        return False, None
    if envelope.payload == PROFILE_READ_MODEL_NEGATIVE_SENTINEL:
        return True, None
    return True, envelope.payload


def _record_profile_read_model_hit(raw: bytes | str | None) -> bytes | None:
    hit, payload = _cached_profile_read_model(raw)
    if not hit:
        return None
    record_profile_read_model_event(
        "profile_read_model_negative_hit"
        if payload is None
        else "profile_read_model_hit",
        payload_bytes=len(payload) if payload is not None else 0,
        revision=profile_read_model_cached_revision(raw),
    )
    return payload


def _variant_json_aggregate(asset_id_column):
    variant_object = func.json_build_object(
        "variant_name",
        MediaVariant.variant_name,
        "object_key",
        MediaVariant.object_key,
        "mime_type",
        MediaVariant.mime_type,
        "width",
        MediaVariant.width,
        "height",
        MediaVariant.height,
        "byte_size",
        MediaVariant.byte_size,
        "sha256",
        MediaVariant.sha256,
    )
    return (
        select(
            func.coalesce(
                func.json_agg(
                    aggregate_order_by(
                        variant_object,
                        MediaVariant.width,
                        MediaVariant.variant_name,
                    )
                ),
                cast(literal("[]"), JSON),
            )
        )
        .where(MediaVariant.asset_id == asset_id_column)
        .correlate(PlayerProfile)
        .scalar_subquery()
    )


def _json_variants(value: Any) -> Iterable[dict[str, Any]]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, bytearray)):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return ()
    if not isinstance(value, list):
        return ()
    return (item for item in value if isinstance(item, dict))


def _media_descriptor(
    asset: MediaAsset | None,
    raw_variants: Any,
):
    if asset is None:
        return None
    descriptor = AssetDescriptor(
        asset_id=str(asset.id),
        purpose=str(asset.purpose),
        status=str(asset.status),
        error_code=asset.error_code,
        variants=tuple(
            VariantRecord(
                variant_name=str(item["variant_name"]),
                object_key=str(item["object_key"]),
                mime_type=str(item["mime_type"]),
                width=int(item["width"]),
                height=int(item["height"]),
                byte_size=int(item["byte_size"]),
                sha256=str(item["sha256"]),
            )
            for item in _json_variants(raw_variants)
            if all(
                key in item
                for key in (
                    "variant_name",
                    "object_key",
                    "mime_type",
                    "width",
                    "height",
                    "byte_size",
                    "sha256",
                )
            )
        ),
    )
    return media_descriptor_response(descriptor)


async def get_profile_avatar_read_model(
    db_session: AsyncSession,
    user_id: str,
) -> ProfileAvatarReadModel | None:
    """Read only the avatar projection required by auth bootstrap.

    The full profile read model also hydrates DeadlockProfile, team and banner
    media and their variant aggregates. Those fields stay on profile
    endpoints; the global SSR shell only needs one ready avatar URL. The
    responsive descriptor is deliberately omitted because SiteHeader already
    has a safe URL fallback and does not render a responsive media surface.
    """

    AvatarAsset = aliased(MediaAsset, name="avatar_asset")
    preferred_avatar_object_key = (
        select(MediaVariant.object_key)
        .where(MediaVariant.asset_id == PlayerProfile.avatar_asset_id)
        .order_by(
            case((MediaVariant.variant_name == "avatar-256", 0), else_=1),
            MediaVariant.width.desc(),
            MediaVariant.variant_name.desc(),
        )
        .limit(1)
        .correlate(PlayerProfile)
        .scalar_subquery()
    )
    row = (
        await db_session.execute(
            select(
                AvatarAsset.status.label("avatar_status"),
                preferred_avatar_object_key.label("avatar_object_key"),
            )
            .select_from(PlayerProfile)
            .outerjoin(AvatarAsset, AvatarAsset.id == PlayerProfile.avatar_asset_id)
            .where(PlayerProfile.user_id == user_id)
        )
    ).first()
    if row is None:
        return None
    avatar_url = None
    if row.avatar_status == "ready" and row.avatar_object_key:
        avatar_url = public_media_url(str(row.avatar_object_key))
    return ProfileAvatarReadModel(
        avatar_url=avatar_url,
        avatar_media=None,
    )


def _revision_timestamp(value: datetime | None) -> int:
    if value is None:
        return 0
    return int(value.timestamp() * 1_000_000)


def profile_read_model_revision(
    profile: PlayerProfile,
    deadlock_profile: DeadlockProfile | None,
    avatar_asset: MediaAsset | None,
    banner_asset: MediaAsset | None,
    team_avatar_asset: MediaAsset | None = None,
) -> int:
    return max(
        _revision_timestamp(getattr(profile, "updated_at", None)),
        _revision_timestamp(getattr(deadlock_profile, "updated_at", None)),
        _revision_timestamp(getattr(avatar_asset, "updated_at", None)),
        _revision_timestamp(getattr(banner_asset, "updated_at", None)),
        _revision_timestamp(getattr(team_avatar_asset, "updated_at", None)),
    )


def _profile_read_model_statement():
    AvatarAsset = aliased(MediaAsset, name="avatar_asset")
    BannerAsset = aliased(MediaAsset, name="banner_asset")
    TeamAvatarAsset = aliased(MediaAsset, name="team_avatar_asset")
    return (
        select(
            PlayerProfile,
            DeadlockProfile,
            AvatarAsset,
            BannerAsset,
            TeamAvatarAsset,
            _variant_json_aggregate(PlayerProfile.avatar_asset_id).label("avatar_variants"),
            _variant_json_aggregate(PlayerProfile.banner_asset_id).label("banner_variants"),
            _variant_json_aggregate(PlayerProfile.team_avatar_asset_id).label("team_avatar_variants"),
        )
        .outerjoin(DeadlockProfile, DeadlockProfile.user_id == PlayerProfile.user_id)
        .outerjoin(AvatarAsset, AvatarAsset.id == PlayerProfile.avatar_asset_id)
        .outerjoin(BannerAsset, BannerAsset.id == PlayerProfile.banner_asset_id)
        .outerjoin(TeamAvatarAsset, TeamAvatarAsset.id == PlayerProfile.team_avatar_asset_id)
        .where(PlayerProfile.user_id == bindparam("profile_user_id", type_=PlayerProfile.user_id.type))
    )


# Reuse the media aliases and correlated aggregates across cold reads.
_PROFILE_READ_MODEL_STATEMENT = _profile_read_model_statement()
# A scalar subquery preserves the live profile when no frozen card exists.
_TOURNAMENT_PROFILE_STATEMENT = _PROFILE_READ_MODEL_STATEMENT.add_columns(
    READY_USER_PROFILE_STATEMENT.scalar_subquery().label("frozen_profile")
)
_TOURNAMENT_LIVE_FIELDS = select(
    PlayerProfile.captain_team_name,
    PlayerProfile.banner_asset_id,
    PlayerProfile.banner_removed,
    PlayerProfile.show_discord,
    PlayerProfile.discord_account,
    PlayerProfile.show_telegram,
    PlayerProfile.telegram_account,
    READY_USER_PROFILE_STATEMENT.scalar_subquery().label("frozen_profile"),
).where(PlayerProfile.user_id == bindparam("user_id", type_=PlayerProfile.user_id.type))


async def resolve_cached_tournament_profile(
    db_session: AsyncSession,
    payload: bytes,
    *,
    tournament_id: str,
    user_id: str,
) -> bytes | None:
    """Recheck banner, contacts and gameplay even on legacy or stale cache hits."""
    row = (
        await db_session.execute(
            _TOURNAMENT_LIVE_FIELDS, ready_user_profile_params(tournament_id, user_id)
        )
    ).one_or_none()
    await release_db_connection(db_session)
    if row is None:
        return None
    live = TournamentScopedProfileResponse.model_validate_json(payload)
    if live.profile.user_id != user_id:
        raise ValueError("Tournament profile identity mismatch.")
    banner = live.profile.banner_media
    if row.banner_asset_id and (banner is None or banner.asset_id != row.banner_asset_id):
        # A new upload won a race with this cache entry. Rebuild only on
        # mismatch so ordinary hits and removals retain the single query.
        refreshed = await _build_and_cache_profile_read_model(user_id, tournament_id)
        return refreshed.payload if isinstance(refreshed, TournamentProfileCard) else refreshed
    live.profile = live.profile.model_copy(update={
        **profile_banner_fields(row, banner),
        **public_profile_contacts(row), "captain_team_name": row.captain_team_name,
    })
    return _card_payload(live, row.frozen_profile)


def _card_payload(
    live: TournamentScopedProfileResponse,
    frozen: dict[str, Any] | None,
) -> bytes:
    if frozen is None:
        return live.model_dump_json(include={"profile", "deadlock_profile"}).encode("utf-8")
    # Explicit public fields only. In particular the assignment's dream slots
    # and any future internal inputs must not cross this boundary.
    gameplay = DeadlockProfileResponse(
        user_id=live.profile.user_id,
        rank=frozen["rank"],
        subrank=frozen["subrank"],
        playtime=frozen["playtime"],
        roles=frozen["roles"],
        pool=frozen["pool"],
        captain_priority=frozen["captain_priority"],
        updated_at=frozen["updated_at"],
    )
    return TournamentScopedProfileResponse(
        profile=live.profile,
        deadlock_profile=gameplay,
        gameplay_frozen=True,
    ).model_dump_json().encode("utf-8")


async def _build_profile_with_session(
    db_session: AsyncSession,
    user_id: str,
) -> ProfileReadModel | None:
    row = (
        await db_session.execute(
            _PROFILE_READ_MODEL_STATEMENT,
            {"profile_user_id": user_id},
        )
    ).one_or_none()
    if row is None:
        return None
    model, _ = _live_profile_from_row(row)
    return model


def _live_profile_from_row(row: Any) -> tuple[ProfileReadModel, TournamentScopedProfileResponse]:
    profile, deadlock_profile, avatar_asset, banner_asset, team_avatar_asset = row[:5]
    avatar_media = _media_descriptor(avatar_asset, row.avatar_variants)
    banner_media = _media_descriptor(banner_asset, row.banner_variants)
    profile_response = TournamentProfileResponse.model_validate(profile).model_copy(
        update={
            "avatar_url": compatibility_media_url(
                avatar_media,
                preferred_variant="avatar-256",
            ),
            **profile_banner_fields(profile, banner_media),
            "avatar_media": avatar_media,
            "team_avatar_media": _media_descriptor(team_avatar_asset, row.team_avatar_variants),
            **public_profile_contacts(profile),
        }
    )
    response = TournamentScopedProfileResponse(
        profile=profile_response,
        deadlock_profile=(
            DeadlockProfileResponse.model_validate(deadlock_profile)
            if deadlock_profile is not None
            else None
        ),
    )
    # Never cache revocable handles. Older app versions also consume these
    # bytes and expect discord_account to exist, even when it is NULL.
    shared = response.model_copy(update={
        "profile": profile_response.model_copy(update={"discord_account": None, "telegram_account": None}),
    })
    payload = _card_payload(shared, None)
    revision = profile_read_model_revision(
        profile,
        deadlock_profile,
        avatar_asset,
        banner_asset,
        team_avatar_asset,
    )
    return ProfileReadModel(revision=revision, payload=payload), response


async def build_profile_read_model(
    user_id: str,
    db_session: AsyncSession | None = None,
) -> ProfileReadModel | None:
    """Build one tournament-profile JSON payload with one DB statement."""

    if db_session is not None:
        return await _build_profile_with_session(db_session, user_id)
    async with session_factory()() as owned_session:
        return await _build_profile_with_session(owned_session, user_id)


async def write_profile_read_model(
    user_id: str,
    *,
    revision: int,
    payload: bytes,
) -> bool:
    client = redis_client(decode_responses=False, shared=True)
    try:
        stored = bool(
            await client.eval(
                _SET_IF_NEWER_SCRIPT,
                1,
                profile_read_model_key(user_id),
                str(int(revision)),
                _encode_envelope(revision=revision, payload=payload),
                str(PROFILE_READ_MODEL_SAFETY_TTL_SECONDS),
            )
        )
        record_profile_read_model_event(
            "profile_read_model_write" if stored else "profile_read_model_stale_write_skipped",
            payload_bytes=len(payload),
            revision=revision,
        )
        return stored
    except _REDIS_UNAVAILABLE as exc:
        record_profile_read_model_event(
            "profile_read_model_redis_error",
            payload_bytes=len(payload),
            revision=revision,
        )
        logger.warning(
            "Redis profile read-model write failed user_id=%s error=%s",
            user_id,
            type(exc).__name__,
        )
        return False


async def _write_negative_profile_read_model(user_id: str) -> bool:
    """Cache an absent profile without replacing a newer positive entry."""

    client = redis_client(decode_responses=False, shared=True)
    try:
        stored = bool(
            await client.set(
                profile_read_model_key(user_id),
                _encode_envelope(
                    revision=0,
                    payload=PROFILE_READ_MODEL_NEGATIVE_SENTINEL,
                ),
                ex=PROFILE_READ_MODEL_NEGATIVE_TTL_SECONDS,
                nx=True,
            )
        )
        record_profile_read_model_event(
            "profile_read_model_negative_write" if stored else "profile_read_model_negative_write_skipped",
            revision=0,
        )
        return stored
    except _REDIS_UNAVAILABLE as exc:
        record_profile_read_model_event("profile_read_model_redis_error")
        logger.warning(
            "Redis negative profile read-model write failed user_id=%s error=%s",
            user_id,
            type(exc).__name__,
        )
        return False


async def _build_and_cache_profile_read_model(
    user_id: str,
    tournament_id: str | None,
) -> bytes | TournamentProfileCard | None:
    started_at = perf_counter()
    record_profile_read_model_event("profile_read_model_db_fallback")
    owner_profile = None
    frozen = None
    if tournament_id is None:
        model = await build_profile_read_model(user_id)
    else:
        async with session_factory()() as session:
            result = await session.execute(
                _TOURNAMENT_PROFILE_STATEMENT,
                {"profile_user_id": user_id, **ready_user_profile_params(tournament_id, user_id)},
            )
            row = result.one_or_none()
            if row is None:
                model = None
            else:
                model, owner_profile = _live_profile_from_row(row)
                if owner_profile.profile.user_id != user_id:
                    raise ValueError("Tournament profile identity mismatch.")
                frozen = row.frozen_profile
    record_profile_read_model_event(
        "profile_read_model_build",
        build_ms=(perf_counter() - started_at) * 1000,
        payload_bytes=len(model.payload) if model is not None else 0,
        revision=model.revision if model is not None else None,
    )
    if model is None:
        await _write_negative_profile_read_model(user_id)
        return None
    await write_profile_read_model(
        user_id,
        revision=model.revision,
        payload=model.payload,
    )
    if owner_profile is None:
        return model.payload
    # Only live bytes cross the user-keyed write. Render from this read even
    # if a newer revision won the CAS while the database session was closing.
    return TournamentProfileCard(_card_payload(owner_profile, frozen))


async def _wait_for_profile_read_model(
    client: Any,
    user_id: str,
) -> bytes | None:
    deadline = asyncio.get_running_loop().time() + PROFILE_READ_MODEL_LOCK_MAX_WAIT_SECONDS
    key = profile_read_model_key(user_id)
    while True:
        await asyncio.sleep(PROFILE_READ_MODEL_LOCK_POLL_INTERVAL_SECONDS)
        raw = await client.get(key)
        hit, payload = _cached_profile_read_model(raw)
        if hit:
            _record_profile_read_model_hit(raw)
            return payload
        if asyncio.get_running_loop().time() >= deadline:
            return None


async def _release_profile_read_model_lock(
    client: Any,
    user_id: str,
    token: str,
) -> None:
    try:
        await client.eval(
            _RELEASE_LOCK_SCRIPT,
            1,
            profile_read_model_lock_key(user_id),
            token,
        )
    except _REDIS_UNAVAILABLE as exc:
        logger.warning(
            "Redis profile read-model lock release failed user_id=%s error=%s",
            user_id,
            type(exc).__name__,
        )


async def get_or_build_profile_read_model(
    user_id: str,
    *,
    pipeline_miss: bool = False,
    tournament_id: str | None = None,
) -> bytes | TournamentProfileCard | None:
    """Only a cold builder may return a scoped card. Cache hits always return live bytes."""

    client = redis_client(decode_responses=False, shared=True)
    token = secrets.token_urlsafe(24)
    lock_acquired = False
    try:
        # A successful tournament pipeline already did the initial GET.
        # Waiters and lock owners must still recheck for concurrent fills.
        if not pipeline_miss:
            raw = await client.get(profile_read_model_key(user_id))
            hit, payload = _cached_profile_read_model(raw)
            if hit:
                _record_profile_read_model_hit(raw)
                return payload

        lock_acquired = bool(
            await client.set(
                profile_read_model_lock_key(user_id),
                token,
                px=PROFILE_READ_MODEL_LOCK_TTL_MILLISECONDS,
                nx=True,
            )
        )
        if not lock_acquired:
            payload = await _wait_for_profile_read_model(client, user_id)
            if payload is not None:
                return payload
            raw = await client.get(profile_read_model_key(user_id))
            hit, payload = _cached_profile_read_model(raw)
            if hit:
                _record_profile_read_model_hit(raw)
                return payload
            lock_acquired = bool(
                await client.set(
                    profile_read_model_lock_key(user_id),
                    token,
                    px=PROFILE_READ_MODEL_LOCK_TTL_MILLISECONDS,
                    nx=True,
                )
            )
        if not lock_acquired:
            raw = await client.get(profile_read_model_key(user_id))
            hit, payload = _cached_profile_read_model(raw)
            if hit:
                _record_profile_read_model_hit(raw)
                return payload
            # Preserve availability if the builder exceeds the bounded wait. The
            # normal path finishes before this point, so this is not a stampede
            # mechanism; it is the bounded Redis-failure fallback.
            return await _build_and_cache_profile_read_model(user_id, tournament_id)

        # A post-lock GET closes the race with a post-commit refresh that won
        # the write between the route pipeline and lock acquisition.
        raw = await client.get(profile_read_model_key(user_id))
        hit, payload = _cached_profile_read_model(raw)
        if hit:
            _record_profile_read_model_hit(raw)
            return payload
        return await _build_and_cache_profile_read_model(user_id, tournament_id)
    except _REDIS_UNAVAILABLE as exc:
        record_profile_read_model_event("profile_read_model_redis_error")
        logger.warning(
            "Redis profile read-model single-flight failed user_id=%s error=%s",
            user_id,
            type(exc).__name__,
        )
        return await _build_and_cache_profile_read_model(user_id, tournament_id)
    finally:
        if lock_acquired:
            await _release_profile_read_model_lock(client, user_id, token)


async def delete_profile_read_model(user_id: str) -> None:
    client = redis_client(decode_responses=False, shared=True)
    try:
        await client.delete(profile_read_model_key(user_id))
    except _REDIS_UNAVAILABLE as exc:
        logger.warning(
            "Redis profile read-model delete failed user_id=%s error=%s",
            user_id,
            type(exc).__name__,
        )


async def refresh_profile_read_model(user_id: str) -> ProfileReadModel | None:
    started_at = perf_counter()
    try:
        model = await build_profile_read_model(user_id)
        record_profile_read_model_event(
            "profile_read_model_build",
            build_ms=(perf_counter() - started_at) * 1000,
            payload_bytes=len(model.payload) if model is not None else 0,
            revision=model.revision if model is not None else None,
        )
        if model is None:
            await delete_profile_read_model(user_id)
            return None
        await write_profile_read_model(
            user_id,
            revision=model.revision,
            payload=model.payload,
        )
        return model
    except Exception:
        record_profile_read_model_event(
            "profile_read_model_db_fallback",
            build_ms=(perf_counter() - started_at) * 1000,
        )
        logger.exception("Profile read-model refresh failed user_id=%s", user_id)
        return None
