from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import bindparam, column, func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from python_packages.platform_domain.tournaments import TournamentWorkflowError
from python_packages.platform_infra.models import (
    Tournament,
    TournamentParticipant,
    TournamentParticipantSlot,
    new_uuid,
)


# Keep a small durable free-slot inventory for ordinary tournaments. Larger
# advertised capacities use sparse slot rows allocated on demand, so creating
# a tournament with the API's upper-bound capacity never expands into millions
# of database rows.
PARTICIPANT_SLOT_MATERIALIZATION_LIMIT = 1024


# PostgreSQL ON CONFLICT inserts opt out of SQLAlchemy's compiler cache.
# Both typed statements return a complete mapped participant, including
# database-generated timestamps, without rereading the participant table.
_INSERT_SQL = """
    INSERT INTO platform.tournament_participants
        (id, tournament_id, user_id, entry_type, status, team_name)
    VALUES (:id, :tournament_id, :user_id, :entry_type, :status, :team_name)
    ON CONFLICT ON CONSTRAINT uq_tournament_participants_tournament_user
    DO NOTHING
    RETURNING id, tournament_id, user_id, entry_type, status, team_name,
              moderation_note, moderated_at, moderated_by_user_id, created_at, updated_at
"""
_PARTICIPANT_BINDS = tuple(
    bindparam(name, type_=TournamentParticipant.__table__.c[name].type)
    for name in ("id", "tournament_id", "user_id", "entry_type", "status", "team_name")
)
_INSERT_PARTICIPANT = select(TournamentParticipant).from_statement(
    text(_INSERT_SQL).bindparams(*_PARTICIPANT_BINDS)
)
# Materialize the locked choice once so an UPDATE rescan cannot pick another slot.
_INSERT_WITH_SLOT = select(TournamentParticipant, column("claimed_slot_id")).from_statement(
    text(f"""
        WITH inserted AS ({_INSERT_SQL}), slot_choice AS MATERIALIZED (
            SELECT inserted.id AS participant_id, candidate.id AS slot_id
            FROM inserted CROSS JOIN LATERAL (
                SELECT id FROM platform.tournament_participant_slots
                WHERE tournament_id = inserted.tournament_id AND participant_id IS NULL
                ORDER BY slot_number ASC LIMIT 1 FOR UPDATE SKIP LOCKED
            ) AS candidate
        ), claimed AS (
            UPDATE platform.tournament_participant_slots AS slot
            SET participant_id = slot_choice.participant_id, claimed_at = NULL, updated_at = :slot_updated_at
            FROM slot_choice
            WHERE slot.id = slot_choice.slot_id
            RETURNING slot.id AS claimed_slot_id, slot.participant_id
        )
        SELECT inserted.*, claimed.claimed_slot_id
        FROM inserted LEFT JOIN claimed ON claimed.participant_id = inserted.id
    """).bindparams(
        *_PARTICIPANT_BINDS,
        bindparam("slot_updated_at", type_=TournamentParticipantSlot.updated_at.type),
    )
)


async def insert_participant_with_capacity(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    user_id: str,
    entry_type: str,
    team_name: str | None,
) -> TournamentParticipant:
    """Insert under the caller's Tournament and User locks. Roll back on failure."""
    params = {
        "id": new_uuid(),
        "tournament_id": tournament.id,
        "user_id": user_id,
        "entry_type": entry_type,
        "status": "registered",
        "team_name": team_name,
    }
    capacity = tournament.max_participants
    if capacity is not None and 1 <= capacity <= PARTICIPANT_SLOT_MATERIALIZATION_LIMIT:
        # LATERAL depends on INSERT RETURNING. A duplicate cannot even lock a
        # candidate. A slot miss returns the new participant with a NULL slot.
        row = (await db_session.execute(
            _INSERT_WITH_SLOT, {**params, "slot_updated_at": datetime.now(UTC)}
        )).one_or_none()
        if row is not None:
            participant, slot_id = row
            if slot_id is None:
                raise TournamentWorkflowError("Tournament participant limit has been reached.")
            return participant
    else:
        participant = await db_session.scalar(_INSERT_PARTICIPANT, params)
        if participant is not None:
            if capacity is not None:
                await claim_participant_slot(
                    db_session, tournament_id=tournament.id, max_participants=capacity,
                    participant_id=participant.id,
                )
            return participant
    raise TournamentWorkflowError("This user is already registered in the tournament.")


async def has_free_participant_slot(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> bool:
    free_slot = await db_session.scalar(
        select(TournamentParticipantSlot.id)
        .where(
            TournamentParticipantSlot.tournament_id == tournament_id,
            TournamentParticipantSlot.participant_id.is_(None),
        )
        .limit(1)
    )
    if free_slot is not None:
        return True

    capacity = await db_session.scalar(
        select(Tournament.max_participants).where(Tournament.id == tournament_id)
    )
    if capacity is None:
        return True
    if capacity <= PARTICIPANT_SLOT_MATERIALIZATION_LIMIT:
        return False
    active_count = await db_session.scalar(
        select(func.count(TournamentParticipant.id)).where(
            TournamentParticipant.tournament_id == tournament_id,
            TournamentParticipant.status.not_in(("withdrawn", "disqualified")),
        )
    )
    return int(active_count or 0) < capacity


async def _claim_sparse_participant_slot(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    max_participants: int,
    participant_id: str,
    claimed_at: datetime | None,
) -> TournamentParticipantSlot:
    """Allocate a sparse slot while the caller owns the tournament lock.

    API lifecycle writers acquire ``Tournament`` before calling this helper;
    the row lock, rather than the sparse ``max()`` probe, is the capacity
    linearization point. Maintenance/repair callers must provide the same
    transaction boundary when they can overlap with participant mutations.
    """

    for _ in range(32):
        next_slot = await db_session.scalar(
            select(func.coalesce(func.max(TournamentParticipantSlot.slot_number), 0) + 1)
            .where(TournamentParticipantSlot.tournament_id == tournament_id)
        )
        if next_slot is None or int(next_slot) > max_participants:
            raise TournamentWorkflowError("Tournament participant limit has been reached.")
        slot = await db_session.scalar(
            postgresql.insert(TournamentParticipantSlot)
            .values(
                id=new_uuid(),
                tournament_id=tournament_id,
                slot_number=int(next_slot),
                participant_id=participant_id,
                claimed_at=claimed_at,
            )
            .on_conflict_do_nothing()
            .returning(TournamentParticipantSlot)
        )
        if slot is not None:
            return slot
    raise TournamentWorkflowError("Tournament participant capacity is contended; retry.")


_FREE_SLOT_ID = (
    select(TournamentParticipantSlot.id)
    .where(
        TournamentParticipantSlot.tournament_id == bindparam("slot_tournament_id"),
        TournamentParticipantSlot.participant_id.is_(None),
    )
    .order_by(TournamentParticipantSlot.slot_number.asc())
    .with_for_update(skip_locked=True)
    .limit(1)
    .scalar_subquery()
)
_CLAIM_PARTICIPANT_SLOT = (
    update(TournamentParticipantSlot)
    .where(TournamentParticipantSlot.id == _FREE_SLOT_ID)
    .values(
        participant_id=bindparam("slot_participant_id"),
        claimed_at=bindparam("slot_claimed_at"),
        updated_at=bindparam("slot_updated_at"),
    )
    .returning(TournamentParticipantSlot)
    .execution_options(synchronize_session=False, populate_existing=True)
)


async def claim_participant_slot(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    max_participants: int | None,
    participant_id: str | None = None,
    claimed_at: datetime | None = None,
) -> TournamentParticipantSlot | None:
    """Claim one capacity slot in the caller's transaction.

    `SKIP LOCKED` is deliberately scoped to this queue-like slot table. It is
    never used to read or lock the authoritative tournament row. API callers
    must already hold the authoritative Tournament row lock before invoking
    this helper.
    """

    if max_participants is None:
        return None
    slot = await db_session.scalar(
        _CLAIM_PARTICIPANT_SLOT,
        {
            "slot_tournament_id": tournament_id,
            "slot_participant_id": participant_id,
            "slot_claimed_at": claimed_at,
            "slot_updated_at": claimed_at or datetime.now(UTC),
        },
    )
    if slot is None:
        if (
            participant_id is None
            or max_participants <= PARTICIPANT_SLOT_MATERIALIZATION_LIMIT
        ):
            raise TournamentWorkflowError("Tournament participant limit has been reached.")
        return await _claim_sparse_participant_slot(
            db_session,
            tournament_id=tournament_id,
            max_participants=max_participants,
            participant_id=participant_id,
            claimed_at=claimed_at,
        )
    return slot


async def release_participant_slot(
    db_session: AsyncSession,
    *,
    participant_id: str,
) -> None:
    slot = await db_session.scalar(
        select(TournamentParticipantSlot)
        .where(TournamentParticipantSlot.participant_id == participant_id)
        .with_for_update()
    )
    if slot is not None:
        slot.participant_id = None
        slot.claimed_at = None
        slot.updated_at = datetime.now(UTC)


async def claim_slot_for_existing_participant(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    participant: TournamentParticipant,
    max_participants: int | None,
    claimed_at: datetime | None = None,
) -> TournamentParticipantSlot | None:
    return await claim_participant_slot(
        db_session,
        tournament_id=tournament_id,
        max_participants=max_participants,
        participant_id=participant.id,
        claimed_at=claimed_at,
    )


async def ensure_participant_slot_claimed(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    max_participants: int | None,
    participant_id: str,
    claimed_at: datetime | None = None,
) -> TournamentParticipantSlot | None:
    """Repair/seed a slot for a participant created outside the API route."""

    if max_participants is None:
        return None
    existing = await db_session.scalar(
        select(TournamentParticipantSlot).where(
            TournamentParticipantSlot.participant_id == participant_id,
        )
    )
    if existing is not None:
        return existing
    return await claim_participant_slot(
        db_session,
        tournament_id=tournament_id,
        max_participants=max_participants,
        participant_id=participant_id,
        claimed_at=claimed_at,
    )
