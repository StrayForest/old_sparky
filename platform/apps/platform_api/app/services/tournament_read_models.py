from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
import json
import logging
from time import perf_counter
from typing import Any, Literal, TypeVar

from fastapi import HTTPException, status
from pydantic import BaseModel, TypeAdapter
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.api.schemas import TournamentBracketResponse, TournamentBracketTeamResponse
from apps.platform_api.app.services.bracket_projection import (
    final_round_number,
    load_bracket_matches,
    load_bracket_roster_rows,
    load_bracket_summary_rows,
)
from apps.platform_api.app.services.tournament_versions import tournament_state_version
from python_packages.platform_infra.db import release_db_connection, session_factory
from python_packages.platform_infra.models import Tournament
from python_packages.platform_infra.performance import record_redis_read_model_event
from python_packages.platform_infra.redis import redis_client

logger = logging.getLogger(__name__)

ReadModelKind = Literal[
    "teams",
    "workspace_detail",
    "bracket_summary",
    "bracket_full",
]
ReadModelT = TypeVar("ReadModelT", bound=BaseModel)
_TEAM_LIST = TypeAdapter(list[TournamentBracketTeamResponse])


class TournamentViewChanged(Exception):
    """Restart from the route's authorization and version preflight."""


# Only active, authorization-independent viewer reads may share a fill.
# Bytes keep mutable DTOs and request sessions private to each request.
_viewer_reads: dict[
    tuple[asyncio.AbstractEventLoop, str, ReadModelKind, int, type[BaseModel]],
    asyncio.Future[bytes | None],
] = {}

READ_MODEL_KEY_PREFIX = "platform:tournament:read-model:v2"
# This is a safety bound only. Consistency is controlled by the revision in
# the envelope and by the CAS write, never by TTL expiry.
READ_MODEL_SAFETY_TTL_SECONDS = 7 * 24 * 60 * 60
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


@dataclass(frozen=True, slots=True)
class ReadModelEnvelope:
    revision: int
    payload: bytes


def read_model_key(
    tournament_id: str,
    model: ReadModelKind,
) -> str:
    return f"{READ_MODEL_KEY_PREFIX}:{model}:{tournament_id}"


def _encode_envelope(*, revision: int, payload: bytes) -> bytes:
    return f"{int(revision)}\n".encode("ascii") + payload


def _decode_envelope(raw: bytes | str | None) -> ReadModelEnvelope | None:
    if raw is None:
        return None
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    revision_bytes, separator, payload = raw_bytes.partition(b"\n")
    if not separator:
        return None
    try:
        revision = int(revision_bytes)
    except (TypeError, ValueError):
        return None
    return ReadModelEnvelope(revision=revision, payload=payload)


def _serialize_payload(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    model_dump_json = getattr(value, "model_dump_json", None)
    if callable(model_dump_json):
        return str(model_dump_json()).encode("utf-8")
    def json_default(item: Any) -> Any:
        model_dump = getattr(item, "model_dump", None)
        if callable(model_dump):
            return model_dump(mode="json")
        return str(item)

    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        default=json_default,
    ).encode("utf-8")


async def _redis_get(
    *,
    tournament_id: str,
    model: ReadModelKind,
    revision: int,
) -> tuple[ReadModelEnvelope | None, float, bool]:
    key = read_model_key(tournament_id, model)
    started_at = perf_counter()
    client = redis_client(decode_responses=False, shared=True)
    try:
        envelope = _decode_envelope(await client.get(key))
        get_ms = (perf_counter() - started_at) * 1000
        if envelope is not None and envelope.revision == int(revision):
            record_redis_read_model_event(
                model=model,
                outcome="hit",
                get_ms=get_ms,
                payload_bytes=len(envelope.payload),
                revision=envelope.revision,
            )
            return envelope, get_ms, True
        record_redis_read_model_event(
            model=model,
            outcome="miss",
            get_ms=get_ms,
            payload_bytes=len(envelope.payload) if envelope is not None else 0,
            revision=revision,
        )
        return envelope, get_ms, False
    except _REDIS_UNAVAILABLE as exc:
        get_ms = (perf_counter() - started_at) * 1000
        logger.warning(
            "Redis read-model GET failed model=%s tournament_id=%s error=%s",
            model,
            tournament_id,
            type(exc).__name__,
        )
        record_redis_read_model_event(
            model=model,
            outcome="error",
            get_ms=get_ms,
            revision=revision,
        )
        return None, get_ms, False


def _cas_args(
    tournament_id: str, model: ReadModelKind, revision: int, payload: bytes,
) -> tuple[str, int, str, str, bytes, str]:
    return (
        _SET_IF_NEWER_SCRIPT,
        1,
        read_model_key(tournament_id, model),
        str(int(revision)),
        _encode_envelope(revision=revision, payload=payload),
        str(READ_MODEL_SAFETY_TTL_SECONDS),
    )


async def _redis_set_if_newer(
    *,
    tournament_id: str,
    model: ReadModelKind,
    revision: int,
    payload: bytes,
) -> tuple[bool, float]:
    started_at = perf_counter()
    client = redis_client(decode_responses=False, shared=True)
    try:
        stored = bool(await client.eval(*_cas_args(tournament_id, model, revision, payload)))
        set_ms = (perf_counter() - started_at) * 1000
        record_redis_read_model_event(
            model=model,
            outcome="write" if stored else "stale_write_skipped",
            set_ms=set_ms,
            payload_bytes=len(payload),
            revision=revision,
        )
        return stored, set_ms
    except _REDIS_UNAVAILABLE as exc:
        set_ms = (perf_counter() - started_at) * 1000
        logger.warning(
            "Redis read-model SET failed model=%s tournament_id=%s error=%s",
            model,
            tournament_id,
            type(exc).__name__,
        )
        record_redis_read_model_event(
            model=model,
            outcome="error",
            set_ms=set_ms,
            payload_bytes=len(payload),
            revision=revision,
        )
        return False, set_ms


async def _publish_projections(
    tournament_id: str, revision: int, values: dict[ReadModelKind, Any],
) -> None:
    """Keep a separate revision guard for each key in one bounded round trip."""
    payloads = {
        model: _TEAM_LIST.dump_json(value) if model == "teams" else _serialize_payload(value)
        for model, value in values.items()
    }
    if len(payloads) == 1:
        model, payload = next(iter(payloads.items()))
        await _redis_set_if_newer(
            tournament_id=tournament_id, model=model, revision=revision, payload=payload,
        )
        return

    started_at = perf_counter()
    try:
        client = redis_client(decode_responses=False, shared=True)
        async with client.pipeline(transaction=False) as pipeline:
            for model, payload in payloads.items():
                pipeline.eval(*_cas_args(tournament_id, model, revision, payload))
            results = await pipeline.execute(raise_on_error=False)
    except _REDIS_UNAVAILABLE as exc:
        # A dropped connection leaves individual results unknown. A missing
        # or stale projection is rebuilt by the next authorized reader.
        results = [exc] * len(payloads)

    # Request logs sum SET time across events. Carry the whole batch on the
    # first outcome without adding a synthetic key or another lifecycle span.
    batch_set_ms = (perf_counter() - started_at) * 1000
    for (model, payload), result in zip(payloads.items(), results, strict=True):
        if isinstance(result, Exception):
            outcome = "error"
            logger.warning(
                "Redis read-model SET failed model=%s tournament_id=%s error=%s",
                model, tournament_id, type(result).__name__,
            )
        else:
            outcome = "write" if result else "stale_write_skipped"
        record_redis_read_model_event(
            model=model, outcome=outcome, set_ms=batch_set_ms,
            payload_bytes=len(payload), revision=revision,
        )
        batch_set_ms = 0.0


async def read_model_read_or_build(
    *,
    tournament_id: str,
    model: ReadModelKind,
    revision: int,
    response_model: type[ReadModelT],
    builder: Callable[[], Awaitable[ReadModelT]],
    read_session: AsyncSession | None = None,
) -> ReadModelT:
    """Read one validated representation, falling back to PostgreSQL.

    Authentication and authorization are intentionally performed by callers
    before invoking this function. A revision-matching Redis hit never calls
    the DB builder. Only pass a read-only request session here. A concurrent
    waiter releases its connection before waiting for the owner's bytes.
    """

    loop = asyncio.get_running_loop()
    key = (loop, tournament_id, model, revision, response_model)
    if (pending := _viewer_reads.get(key)) is not None:
        if read_session is not None:
            await release_db_connection(read_session)
        payload = await asyncio.shield(pending)
        if payload is None:
            # All waiters restart independently from fresh access checks.
            # Never elect another builder with this obsolete preflight.
            raise TournamentViewChanged
        return response_model.model_validate_json(payload)

    pending = loop.create_future()
    _viewer_reads[key] = pending
    shared = None
    try:
        value, shared = await _read_or_build(
            tournament_id=tournament_id,
            model=model,
            revision=revision,
            response_model=response_model,
            builder=builder,
            read_session=read_session,
        )
        return value
    finally:
        _viewer_reads.pop(key)
        # A crossed revision, cancellation or error wakes all waiters with
        # the same retry signal, never with partial bytes or an exception.
        pending.set_result(shared)


async def _current_version(db_session: AsyncSession, tournament_id: str) -> int | None:
    # Read columns directly to avoid reusing a stale ORM identity.
    current = (
        await db_session.execute(
            select(Tournament.updated_at, Tournament.created_at, Tournament.bracket_revision)
            .where(Tournament.id == tournament_id)
        )
    ).first()
    return tournament_state_version(current) if current is not None else None


async def ensure_current_tournament_version(
    db_session: AsyncSession, tournament_id: str, revision: int,
) -> None:
    current = await _current_version(db_session, tournament_id)
    if current is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    if current != revision:
        raise TournamentViewChanged


async def _read_or_build(
    *,
    tournament_id: str,
    model: ReadModelKind,
    revision: int,
    response_model: type[ReadModelT],
    builder: Callable[[], Awaitable[ReadModelT]],
    read_session: AsyncSession | None,
) -> tuple[ReadModelT, bytes]:
    envelope, _get_ms, hit = await _redis_get(
        tournament_id=tournament_id,
        model=model,
        revision=revision,
    )
    if hit and envelope is not None:
        return response_model.model_validate_json(envelope.payload), envelope.payload

    build_started_at = perf_counter()
    value = await builder()
    if read_session is not None:
        # A writer can commit between the authorized preflight and the last
        # graph query. Never share a crossed revision or refill a deleted key.
        await ensure_current_tournament_version(read_session, tournament_id, revision)
    payload = _serialize_payload(value)
    build_ms = (perf_counter() - build_started_at) * 1000
    record_redis_read_model_event(
        model=model,
        outcome="build",
        build_ms=build_ms,
        payload_bytes=len(payload),
        revision=revision,
    )
    stored, _set_ms = await _redis_set_if_newer(
        tournament_id=tournament_id,
        model=model,
        revision=revision,
        payload=payload,
    )
    if not stored:
        # A Redis outage is a normal DB-backed response path. Do not make a
        # read fail merely because the shared cache cannot be written.
        record_redis_read_model_event(
            model=model,
            outcome="fallback_db",
            payload_bytes=len(payload),
            revision=revision,
        )
    return value, payload


async def delete_tournament_read_models(
    tournament_id: str,
    models: Iterable[ReadModelKind],
) -> None:
    client = redis_client(decode_responses=False, shared=True)
    keys = [read_model_key(tournament_id, model) for model in models]
    if not keys:
        return
    try:
        await client.delete(*keys)
    except _REDIS_UNAVAILABLE as exc:
        logger.warning(
            "Redis read-model DELETE failed tournament_id=%s error=%s",
            tournament_id,
            type(exc).__name__,
        )


async def _build_selected_read_models_from_authoritative_db(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    selected: tuple[ReadModelKind, ...],
) -> dict[ReadModelKind, Any]:
    """Build selected projections from one bounded team/match/profile load."""

    from apps.platform_api.app.api.routes import tournaments as tournament_routes

    selected_set = set(selected)
    needs_full_teams = bool(
        selected_set & {"teams", "workspace_detail", "bracket_full"}
    )
    needs_summary_teams = "bracket_summary" in selected_set
    match_rows = []
    member_rows = []
    member_profiles: dict[str, Any] = {}
    if needs_full_teams:
        team_rows, member_rows = await load_bracket_roster_rows(
            db_session, tournament_id=tournament.id,
        )
        if member_rows:
            member_profiles = await tournament_routes.resolve_bracket_member_profiles(
                db_session,
                [
                    (row.user_id, row.handle, row.profile_display_name, row.user_display_name, row.avatar_asset_id)
                    for row in member_rows
                ],
            )
        if selected_set & {"bracket_summary", "bracket_full"}:
            match_rows = await load_bracket_matches(
                db_session, tournament_id=tournament.id,
            )
    else:
        match_rows, team_rows = await load_bracket_summary_rows(
            db_session, tournament_id=tournament.id,
        )
    full_teams = (
        tournament_routes.serialize_deadlock_bracket_teams(
            team_rows,
            member_rows,
            include_members=True,
            member_profiles=member_profiles,
        )
        if needs_full_teams
        else []
    )
    summary_teams = (
        tournament_routes.serialize_deadlock_bracket_teams(
            team_rows,
            (),
            include_members=False,
        )
        if needs_summary_teams
        else []
    )
    total_rounds = final_round_number(match_rows)
    bracket_status = "ready" if match_rows else "teams_ready" if team_rows else "pending"
    capabilities = tournament_routes.bracket_capabilities(
        tournament_status=tournament.status,
        can_manage=False,
    )
    result: dict[ReadModelKind, Any] = {}
    if "teams" in selected:
        result["teams"] = full_teams
    if "workspace_detail" in selected:
        result["workspace_detail"] = TournamentBracketResponse(
            tournament_id=tournament.id,
            tournament_status=tournament.status,
            status=(
                "pending"
                if tournament.status == "registration_open"
                else ("ready" if int(tournament.bracket_revision or 0) > 0 else "teams_ready" if full_teams else "pending")
            ),
            revision=int(tournament.bracket_revision or 0),
            can_manage=False,
            capabilities=capabilities,
            teams=[] if tournament.status == "registration_open" else full_teams,
            matches=[],
        )
    matches = [
        tournament_routes.serialize_bracket_match_projection(
            match, tournament=tournament, total_rounds=total_rounds,
        )
        for match in match_rows
    ]
    for model, teams in (("bracket_summary", summary_teams), ("bracket_full", full_teams)):
        if model not in selected:
            continue
        result[model] = TournamentBracketResponse(
            tournament_id=tournament.id,
            tournament_status=tournament.status,
            status=bracket_status,
            revision=int(tournament.bracket_revision or 0),
            can_manage=False,
            capabilities=capabilities,
            teams=teams,
            matches=matches,
        )
    return result


async def refresh_tournament_read_models(
    tournament_id: str,
    models: Iterable[ReadModelKind],
) -> None:
    """Rebuild selected models after a successful authoritative commit."""

    selected = tuple(dict.fromkeys(models))
    if not selected:
        return
    try:
        async with session_factory()() as db_session:
            tournament = await db_session.scalar(
                select(Tournament).where(Tournament.id == str(tournament_id))
            )
            if tournament is not None:
                revision = tournament_state_version(tournament)
                values = await _build_selected_read_models_from_authoritative_db(
                    db_session,
                    tournament=tournament,
                    selected=selected,
                )
                if await _current_version(db_session, tournament_id) != revision:
                    return
        # All values are detached projections. Return the connection before
        # serializing large rosters and waiting for Redis.
        if tournament is None:
            await delete_tournament_read_models(tournament_id, selected)
        else:
            await _publish_projections(tournament_id, revision, values)
    except Exception:
        logger.exception(
            "Failed tournament read-model refresh "
            "tournament_id=%s models=%s",
            tournament_id,
            selected,
        )
