"""Tournament-local gameplay inputs captured at the Ready Check boundary."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import JSON, ColumnElement, Select, String, bindparam, exists, func, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from python_packages.platform_domain.tournaments import normalize_tournament_allowed_ranks
from python_packages.platform_infra.models import (
    DeadlockDreamSlot,
    DeadlockProfile,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentParticipant,
    User,
)


@contextmanager
def ready_profile_read_scope(db_session: AsyncSession) -> Iterator[None]:
    """Reuse only immutable, round-bound data within one locked workflow step."""
    if "ready_profile_snapshots" in db_session.info:
        yield
        return
    cache: dict[tuple[str, int], dict[str, dict[str, Any]] | None] = {}
    db_session.info["ready_profile_snapshots"] = cache
    try:
        yield
    finally:
        db_session.info.pop("ready_profile_snapshots", None)


async def freeze_ready_profiles(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    ready_round: TournamentDeadlockReadyRound,
) -> None:
    """Called under the tournament lock by each active-to-closed writer."""
    if tournament.admin_test_fixture:
        # Manual fixtures deliberately prepare more players after closure.
        return
    if ready_round.tournament_id != tournament.id or ready_round.status != "closed":
        raise ValueError("Expected this tournament's closing Ready Check.")

    await db_session.flush()
    # One PostgreSQL statement sees a coherent profile and slot collection
    # even during a profile replacement. A vote admitted before close can
    # finish committing afterwards. Freeze the eligible set, then require a
    # persisted YES at consumption time. Check occupancy only at selection.
    slots = (
        select(
            func.jsonb_agg(
                aggregate_order_by(
                    func.jsonb_build_object(
                        "slot_number", DeadlockDreamSlot.slot_number,
                        "allowed_roles", DeadlockDreamSlot.allowed_roles,
                        "desired_heroes", DeadlockDreamSlot.desired_heroes,
                    ),
                    DeadlockDreamSlot.slot_number,
                )
            )
        )
        .where(DeadlockDreamSlot.user_id == DeadlockProfile.user_id)
        .correlate(DeadlockProfile)
        .scalar_subquery()
    )
    query = (
        select(
            DeadlockProfile.user_id,
            DeadlockProfile.rank,
            DeadlockProfile.subrank,
            DeadlockProfile.playtime,
            DeadlockProfile.pool,
            DeadlockProfile.roles,
            DeadlockProfile.captain_priority,
            DeadlockProfile.updated_at,
            slots.label("dream_slots"),
        )
        .join(TournamentParticipant, TournamentParticipant.user_id == DeadlockProfile.user_id)
        .join(User, User.id == DeadlockProfile.user_id)
        .where(
            TournamentParticipant.tournament_id == tournament.id,
            TournamentParticipant.status.not_in(("withdrawn", "disqualified")),
            User.status == "active",
            User.tournament_banned_at.is_(None),
        )
    )
    # Rank can change after registration. Apply the same normalized rank
    # policy at close and never consult a later live rank for this round.
    allowed_ranks = normalize_tournament_allowed_ranks(tournament.allowed_ranks)
    if allowed_ranks:
        query = query.where(DeadlockProfile.rank.in_(allowed_ranks))
    rows = await db_session.execute(query)
    eligible = set(ready_round.eligible_user_ids or ())
    snapshot = {
        row.user_id: {
            "rank": row.rank,
            "subrank": row.subrank,
            "playtime": row.playtime,
            "pool": row.pool,
            "roles": row.roles,
            "captain_priority": row.captain_priority,
            "updated_at": row.updated_at.isoformat(),
            "dream_slots": row.dream_slots or [],
        }
        for row in rows if not eligible or row.user_id in eligible
    }
    frozen_id = await db_session.scalar(
        update(TournamentDeadlockReadyRound)
        .where(
            TournamentDeadlockReadyRound.id == ready_round.id,
            TournamentDeadlockReadyRound.tournament_id == tournament.id,
            TournamentDeadlockReadyRound.status == "closed",
            TournamentDeadlockReadyRound.profile_snapshot.is_(None),
        )
        .values(profile_snapshot=snapshot)
        .returning(TournamentDeadlockReadyRound.id)
        .execution_options(synchronize_session=False)
    )
    cache = db_session.info.get("ready_profile_snapshots")
    if cache is not None and frozen_id is not None:
        cache[tournament.id, frozen_id] = snapshot


def _snapshot_query(
    tournament_id: str | ColumnElement[str], column: Any, round_id: int | None = None
) -> Select:
    if round_id is not None:
        return select(column).where(
            TournamentDeadlockReadyRound.tournament_id == tournament_id,
            TournamentDeadlockReadyRound.id == round_id,
        )
    # A roster card follows its published/locked run, even if a newer
    # workflow round exists. Before publication use the current Ready Check.
    roster_round = (
        select(TournamentDeadlockAssignmentRun.source_ready_round_id)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status.in_(("published", "locked")),
        )
        .scalar_subquery()
    )
    latest_round = (
        select(TournamentDeadlockReadyRound.id)
        .where(TournamentDeadlockReadyRound.tournament_id == tournament_id)
        .order_by(TournamentDeadlockReadyRound.created_at.desc(), TournamentDeadlockReadyRound.id.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    return (
        select(column)
        .where(TournamentDeadlockReadyRound.tournament_id == tournament_id)
        .where(TournamentDeadlockReadyRound.id == func.coalesce(roster_round, latest_round))
    )


async def load_ready_profile_snapshot(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    round_id: int | None = None,
) -> dict[str, dict[str, Any]] | None:
    """A NULL snapshot retains live behavior for active, fixture and legacy rounds."""
    cache = db_session.info.get("ready_profile_snapshots")
    if cache is not None and (tournament_id, round_id) in cache:
        return cache[tournament_id, round_id]
    query = _snapshot_query(tournament_id, TournamentDeadlockReadyRound.profile_snapshot, round_id)
    snapshot = await db_session.scalar(query.execution_options(assignment_lock_stage="snapshot"))
    if cache is not None and round_id is not None:
        cache[tournament_id, round_id] = snapshot
    return snapshot


def roster_profile_source(tournament_id: ColumnElement[str]):
    """Share the player card's round selection with the selected roster."""
    return _snapshot_query(tournament_id, TournamentDeadlockReadyRound.id).add_columns(
        TournamentDeadlockReadyRound.profile_snapshot
    ).subquery()


def _ready_user_profile_statement() -> Select:
    tournament_id = bindparam("tournament_id", type_=String(36))
    # The JSONB key is text, while the vote's user_id is varchar.
    snapshot_key = bindparam("snapshot_key", type_=JSON.JSONStrIndexType())
    snapshot = TournamentDeadlockReadyRound.profile_snapshot[snapshot_key]
    return _snapshot_query(tournament_id, snapshot).where(
        exists(
            select(1).where(
                TournamentDeadlockReadyVote.round_id == TournamentDeadlockReadyRound.id,
                TournamentDeadlockReadyVote.user_id == bindparam("user_id", type_=String(36)),
                TournamentDeadlockReadyVote.choice == "yes",
            )
        )
    )


# Reuse the query structure only. Each authorized card read still checks the
# current source round, vote and snapshot in PostgreSQL.
READY_USER_PROFILE_STATEMENT = _ready_user_profile_statement()


def ready_user_profile_params(tournament_id: str, user_id: str) -> dict[str, str]:
    """Keep the vote and JSONB lookup bound to the same player."""
    return {"tournament_id": tournament_id, "snapshot_key": user_id, "user_id": user_id}


async def load_ready_user_profile(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    """Fetch one gameplay record. The caller still owns visibility and field selection."""
    return await db_session.scalar(
        READY_USER_PROFILE_STATEMENT,
        ready_user_profile_params(tournament_id, user_id),
    )
