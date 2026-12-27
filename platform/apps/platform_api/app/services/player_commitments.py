from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable

from sqlalchemy import (
    ColumnElement, Insert, Select, String, Subquery, bindparam, cast, exists, func,
    insert, literal, literal_column, or_, select, update,
)
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import AliasedClass

from apps.platform_api.app.services.tournament_teams import materialized_roster_members
from python_packages.platform_domain.tournament_dates import tournament_dates
from python_packages.platform_domain.tournaments import TournamentWorkflowError
from python_packages.platform_infra.models import (
    PlayerTournamentCommitment,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentMatch,
    TournamentTeam,
    TournamentTeamMember,
    User,
)


@dataclass(frozen=True, slots=True)
class AssignmentRosterMember:
    user_id: str
    team_id: str
    team_name: str


@dataclass(frozen=True, slots=True)
class ActiveCommitmentView:
    id: str
    tournament_id: str
    tournament_slug: str
    tournament_name: str
    assignment_run_id: str
    team_id: str
    team_name: str
    activated_at: datetime


@dataclass(frozen=True, slots=True)
class CommitmentReconciliationResult:
    terminal_released: int
    eliminated_released: int
    mismatched_released: int

    @property
    def released_total(self) -> int:
        return self.terminal_released + self.eliminated_released + self.mismatched_released


class PlayerCommitmentConflict(RuntimeError):
    def __init__(self, commitments: Iterable[ActiveCommitmentView]) -> None:
        self.commitments = tuple(commitments)
        super().__init__("One or more players already have an active tournament commitment.")


def is_commitment_conflict(exc: IntegrityError) -> bool:
    """Recognize only this exclusion violation, including asyncpg's wrapped error."""
    for error in (exc.orig, getattr(exc.orig, "__cause__", None)):
        if getattr(error, "constraint_name", None) == "ex_player_commitments_active_dates":
            return True
    return False


def _period(starts_at: datetime | None, ends_on: date | None) -> Range[date]:
    dates = tournament_dates(starts_at, ends_on)
    return Range(*dates, bounds="[]") if dates else Range()


def commitment_overlaps(
    commitment: type[PlayerTournamentCommitment] | AliasedClass[PlayerTournamentCommitment],
    tournament: Tournament | type[Tournament] | AliasedClass[Tournament] | str,
) -> ColumnElement[bool]:
    """Scope an active-row query to a tournament, including its own roster."""
    if isinstance(tournament, str):
        period = (
            select(Tournament.commitment_period)
            .where(Tournament.id == tournament)
            .correlate(None)
            .scalar_subquery()
        )
    elif isinstance(tournament, Tournament):
        period = _period(tournament.starts_at, tournament.ends_on)
    else:
        period = tournament.commitment_period
    return commitment.commitment_period.overlaps(period)


def historical_assignment_roster_members(
    run_row: TournamentDeadlockAssignmentRun,
) -> tuple[AssignmentRosterMember, ...]:
    """Read a historical assignment snapshot for diagnostics/tests.

    Current commitment and bracket decisions use normalized team and member
    rows. This parser is only for historical inspection.
    """

    snapshot = dict(run_row.result_snapshot or {})
    members: dict[str, AssignmentRosterMember] = {}
    for raw_team in list(snapshot.get("teams") or []):
        if not isinstance(raw_team, dict):
            continue
        team_id = str(raw_team.get("team_id") or "").strip()
        if not team_id:
            continue
        team_name = str(raw_team.get("team_name") or f"Team {team_id}").strip() or f"Team {team_id}"
        raw_members: list[Any] = [raw_team.get("captain")]
        raw_members.extend(
            slot.get("assigned_player")
            for slot in list(raw_team.get("starter_slots") or [])
            if isinstance(slot, dict)
        )
        reserve_slot = raw_team.get("reserve_slot")
        if isinstance(reserve_slot, dict):
            raw_members.append(reserve_slot.get("assigned_player"))
        for raw_member in raw_members:
            if not isinstance(raw_member, dict):
                continue
            user_id = str(raw_member.get("user_id") or "").strip()
            if not user_id:
                continue
            members[user_id] = AssignmentRosterMember(
                user_id=user_id,
                team_id=team_id,
                team_name=team_name,
            )
    return tuple(sorted(members.values(), key=lambda item: item.user_id))


# Compatibility for diagnostics/tests that imported the old helper name. It
# remains explicitly historical and is never used by live commitment reads.
assignment_roster_members = historical_assignment_roster_members


async def lock_commitment_users(db_session: AsyncSession, user_ids: Iterable[str]) -> tuple[str, ...]:
    normalized = tuple(sorted({str(user_id) for user_id in user_ids if str(user_id)}))
    if not normalized:
        return ()
    locked = (
        await db_session.scalars(
            select(User.id)
            .where(User.id.in_(normalized))
            .order_by(User.id.asc())
            .with_for_update()
        )
    ).all()
    return tuple(str(user_id) for user_id in locked)


async def active_commitments_by_user(
    db_session: AsyncSession,
    user_ids: Iterable[str],
    *,
    tournament_id: str,
) -> dict[str, ActiveCommitmentView]:
    return await _overlapping_commitments(
        db_session, user_ids, commitment_overlaps(PlayerTournamentCommitment, tournament_id)
    )


async def _overlapping_commitments(
    db_session: AsyncSession,
    user_ids: Iterable[str],
    overlap: ColumnElement[bool],
    *,
    exclude_tournament_id: str | None = None,
) -> dict[str, ActiveCommitmentView]:
    normalized = tuple(sorted({str(user_id) for user_id in user_ids if str(user_id)}))
    if not normalized:
        return {}
    stmt = (
        select(PlayerTournamentCommitment, Tournament.slug, Tournament.name)
        .join(Tournament, Tournament.id == PlayerTournamentCommitment.tournament_id)
        .where(
            PlayerTournamentCommitment.user_id.in_(normalized),
            PlayerTournamentCommitment.released_at.is_(None),
            overlap,
        )
        # A long event can overlap several otherwise disjoint commitments.
        # Return the earliest conflict per user for deterministic diagnostics.
        .distinct(PlayerTournamentCommitment.user_id)
        .order_by(
            PlayerTournamentCommitment.user_id,
            PlayerTournamentCommitment.commitment_period,
            PlayerTournamentCommitment.id,
        )
    )
    if exclude_tournament_id is not None:
        stmt = stmt.where(PlayerTournamentCommitment.tournament_id != exclude_tournament_id)
    rows = (await db_session.execute(stmt)).all()
    return {
        commitment.user_id: ActiveCommitmentView(
            id=commitment.id,
            tournament_id=commitment.tournament_id,
            tournament_slug=str(tournament_slug),
            tournament_name=str(tournament_name),
            assignment_run_id=commitment.assignment_run_id,
            team_id=commitment.team_id,
            team_name=commitment.team_name,
            activated_at=commitment.activated_at,
        )
        for commitment, tournament_slug, tournament_name in rows
    }


async def ensure_commitment_dates_available(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    starts_at: datetime | None,
    ends_on: date | None,
) -> None:
    """Check proposed dates under the caller's tournament lock, before mutation."""
    proposed = _period(starts_at, ends_on)
    if proposed == _period(tournament.starts_at, tournament.ends_on):
        return
    active_users = await db_session.scalars(
        select(PlayerTournamentCommitment.user_id).where(
            PlayerTournamentCommitment.tournament_id == tournament.id,
            PlayerTournamentCommitment.released_at.is_(None),
        )
    )
    locked_users = await lock_commitment_users(db_session, active_users)
    conflicts = await _overlapping_commitments(
        db_session,
        locked_users,
        PlayerTournamentCommitment.commitment_period.overlaps(proposed),
        exclude_tournament_id=tournament.id,
    )
    if conflicts:
        raise PlayerCommitmentConflict(conflicts.values())


def _assignment_roster(tournament_id: str | ColumnElement[str], run_id: str) -> Select:
    return (
        select(
            TournamentTeamMember.user_id,
            TournamentTeam.tournament_id,
            TournamentTeam.source_assignment_run_id,
            TournamentTeam.team_key,
            TournamentTeam.name,
            Tournament.commitment_period,
        )
        .select_from(TournamentTeamMember)
        .join(TournamentTeam, TournamentTeam.id == TournamentTeamMember.team_id)
        .join(Tournament, Tournament.id == TournamentTeam.tournament_id)
        .where(
            TournamentTeamMember.tournament_id == tournament_id,
            TournamentTeam.tournament_id == tournament_id,
            TournamentTeam.source_assignment_run_id == run_id,
        )
    )


def _assignment_insert(roster: Subquery, activated_at: datetime) -> Insert:
    source = select(
        cast(func.gen_random_uuid(), String(36)),
        roster.c.user_id,
        roster.c.tournament_id,
        roster.c.source_assignment_run_id,
        roster.c.team_key,
        roster.c.name,
        roster.c.commitment_period,
        literal(activated_at),
    ).order_by(roster.c.user_id)
    # The exclusion constraint remains authoritative if a competing insert
    # arrives after the availability check. Never discard such a conflict.
    return insert(PlayerTournamentCommitment.__table__).from_select(
        [
            "id", "user_id", "tournament_id", "assignment_run_id",
            "team_id", "team_name", "commitment_period", "activated_at",
        ],
        source,
    )


def _assignment_activation(
    run_row: TournamentDeadlockAssignmentRun, *, activated_at: datetime, member_count: int
) -> Select:
    tournament_id = bindparam("roster_tournament_id", run_row.tournament_id, type_=String(36))
    roster = _assignment_roster(tournament_id, run_row.id).cte("roster").prefix_with("MATERIALIZED")
    # All rows belong to one tournament. An empty roster has no period or
    # overlapping users. INTERSECT reads each set independently, avoiding an
    # array membership scan for every unrelated active commitment.
    period = select(roster.c.commitment_period).limit(literal_column("1")).scalar_subquery()
    active = select(PlayerTournamentCommitment.user_id).where(
        PlayerTournamentCommitment.released_at.is_(None),
        PlayerTournamentCommitment.commitment_period.overlaps(period),
    )
    overlap = select(roster.c.user_id).intersect(active).exists()
    checks = select(
        func.count(func.distinct(roster.c.user_id)).label("roster_size"),
        overlap.label("has_overlap"),
    ).cte("checks").prefix_with("MATERIALIZED")
    # A data-modifying CTE always runs. Gate its input so mismatches and
    # partial rosters reach the caller without inserting even one row.
    verified = select(roster).select_from(roster.join(
        checks, (checks.c.roster_size == member_count) & ~checks.c.has_overlap
    )).subquery()
    inserted = _assignment_insert(verified, activated_at).returning(literal_column("1")).cte()
    return select(
        checks.c.roster_size,
        checks.c.has_overlap,
        select(func.count()).select_from(inserted).scalar_subquery(),
    ).execution_options(assignment_lock_stage="activate")


async def activate_materialized_assignment(
    db_session: AsyncSession,
    *,
    run_row: TournamentDeadlockAssignmentRun,
    activated_at: datetime,
    member_count: int,
) -> int:
    """Activate the roster just verified under the tournament and user locks."""

    statement = _assignment_activation(run_row, activated_at=activated_at, member_count=member_count)
    roster_size, has_active_commitment, count = (await db_session.execute(statement)).one()
    if roster_size != member_count:
        raise TournamentWorkflowError("The materialized roster does not match the assignment.")
    if has_active_commitment:
        created = await create_assignment_commitments(
            db_session, run_row=run_row, activated_at=activated_at
        )
        return len(created)
    if count != member_count:
        raise TournamentWorkflowError("The materialized roster changed during activation.")
    return count


async def create_assignment_commitments(
    db_session: AsyncSession,
    *,
    run_row: TournamentDeadlockAssignmentRun,
    activated_at: datetime,
) -> tuple[PlayerTournamentCommitment, ...]:
    roster = tuple(
        AssignmentRosterMember(
            user_id=user_id,
            team_id=team_key,
            team_name=team_name,
        )
        for user_id, team_key, team_name in await materialized_roster_members(
            db_session,
            tournament_id=run_row.tournament_id,
            assignment_run_id=run_row.id,
        )
    )
    conflicts = await active_commitments_by_user(
        db_session,
        [member.user_id for member in roster],
        tournament_id=run_row.tournament_id,
    )
    conflicting_commitments = {
        member.user_id: conflicts[member.user_id]
        for member in roster
        if member.user_id in conflicts
        and (
            conflicts[member.user_id].tournament_id != run_row.tournament_id
            or conflicts[member.user_id].assignment_run_id != run_row.id
            or conflicts[member.user_id].team_id != member.team_id
        )
    }
    if conflicting_commitments:
        raise PlayerCommitmentConflict(conflicting_commitments.values())

    commitments = tuple(
        PlayerTournamentCommitment(
            user_id=member.user_id,
            tournament_id=run_row.tournament_id,
            assignment_run_id=run_row.id,
            team_id=member.team_id,
            team_name=member.team_name,
            activated_at=activated_at,
        )
        for member in roster
        if member.user_id not in conflicts
    )
    db_session.add_all(commitments)
    await db_session.flush()
    return commitments


async def release_active_commitments(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    released_at: datetime,
    release_reason: str,
    team_ids: Iterable[str] | None = None,
    user_ids: Iterable[str] | None = None,
) -> int:
    stmt = (
        update(PlayerTournamentCommitment)
        .where(
            PlayerTournamentCommitment.tournament_id == tournament_id,
            PlayerTournamentCommitment.released_at.is_(None),
        )
        .values(released_at=released_at, release_reason=release_reason)
    )
    normalized_team_ids = tuple(sorted({str(team_id) for team_id in team_ids or () if str(team_id)}))
    normalized_user_ids = tuple(sorted({str(user_id) for user_id in user_ids or () if str(user_id)}))
    if team_ids is not None and not normalized_team_ids:
        return 0
    if user_ids is not None and not normalized_user_ids:
        return 0
    if normalized_team_ids:
        stmt = stmt.where(PlayerTournamentCommitment.team_id.in_(normalized_team_ids))
    if normalized_user_ids:
        stmt = stmt.where(PlayerTournamentCommitment.user_id.in_(normalized_user_ids))
    result = await db_session.execute(stmt)
    return int(result.rowcount or 0)


async def reactivate_team_commitments(
    db_session: AsyncSession,
    *,
    run_row: TournamentDeadlockAssignmentRun,
    team_id: str,
    activated_at: datetime,
) -> int:
    team_roster = tuple(
        AssignmentRosterMember(
            user_id=user_id,
            team_id=team_key,
            team_name=team_name,
        )
        for user_id, team_key, team_name in await materialized_roster_members(
            db_session,
            tournament_id=run_row.tournament_id,
            assignment_run_id=run_row.id,
        )
        if team_key == str(team_id)
    )
    return await reactivate_roster_members(
        db_session,
        run_row=run_row,
        roster_members=team_roster,
        activated_at=activated_at,
    )


async def reactivate_roster_members(
    db_session: AsyncSession,
    *,
    run_row: TournamentDeadlockAssignmentRun,
    roster_members: Iterable[AssignmentRosterMember],
    activated_at: datetime,
) -> int:
    roster = tuple(roster_members)
    await lock_commitment_users(db_session, [member.user_id for member in roster])
    existing = await active_commitments_by_user(
        db_session, [member.user_id for member in roster], tournament_id=run_row.tournament_id
    )
    roster_by_user_id = {member.user_id: member for member in roster}
    conflicts = {
        user_id: commitment
        for user_id, commitment in existing.items()
        if commitment.tournament_id != run_row.tournament_id
        or commitment.assignment_run_id != run_row.id
        or commitment.team_id != roster_by_user_id[user_id].team_id
    }
    if conflicts:
        raise PlayerCommitmentConflict(conflicts.values())
    missing = [member for member in roster if member.user_id not in existing]
    db_session.add_all(
        PlayerTournamentCommitment(
            user_id=member.user_id,
            tournament_id=run_row.tournament_id,
            assignment_run_id=run_row.id,
            team_id=member.team_id,
            team_name=member.team_name,
            activated_at=activated_at,
        )
        for member in missing
    )
    await db_session.flush()
    return len(missing)


async def reactivate_viable_tournament_commitments(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    activated_at: datetime,
) -> int:
    run_row = await db_session.scalar(
        select(TournamentDeadlockAssignmentRun)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status == "locked",
        )
        .order_by(
            TournamentDeadlockAssignmentRun.locked_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.created_at.desc(),
            TournamentDeadlockAssignmentRun.id.desc(),
        )
        .limit(1)
    )
    if run_row is None:
        return 0

    eliminated_team_ids: set[str] = set()
    completed_matches = (
        await db_session.scalars(
            select(TournamentMatch).where(
                TournamentMatch.tournament_id == tournament_id,
                TournamentMatch.status == "completed",
            )
        )
    ).all()
    for match in completed_matches:
        team_ids = (match.home_team_id, match.away_team_id)
        if match.winner_team_id in team_ids:
            eliminated_team_ids.update(
                str(team_id)
                for team_id in team_ids
                if team_id and team_id != match.winner_team_id
            )

    viable_roster = tuple(
        AssignmentRosterMember(
            user_id=user_id,
            team_id=team_key,
            team_name=team_name,
        )
        for user_id, team_key, team_name in await materialized_roster_members(
            db_session,
            tournament_id=tournament_id,
            assignment_run_id=run_row.id,
        )
        if team_key not in eliminated_team_ids
    )
    return await reactivate_roster_members(
        db_session,
        run_row=run_row,
        roster_members=viable_roster,
        activated_at=activated_at,
    )


async def lock_active_commitment_tournaments(
    db_session: AsyncSession,
) -> tuple[str, ...]:
    tournament_ids = tuple(
        sorted(
            {
                str(tournament_id)
                for tournament_id in (
                    await db_session.scalars(
                        select(PlayerTournamentCommitment.tournament_id).where(
                            PlayerTournamentCommitment.released_at.is_(None)
                        )
                    )
                ).all()
            }
        )
    )
    if not tournament_ids:
        return ()
    locked_ids = (
        await db_session.scalars(
            select(Tournament.id)
            .where(Tournament.id.in_(tournament_ids))
            .order_by(Tournament.id.asc())
            .with_for_update()
        )
    ).all()
    return tuple(str(tournament_id) for tournament_id in locked_ids)


async def reconcile_player_commitments(
    db_session: AsyncSession,
    *,
    now: datetime,
) -> CommitmentReconciliationResult:
    # Reconciliation is a workflow writer.  Lock every affected stable parent
    # row first, in deterministic id order, before deriving release decisions.
    locked_tournament_ids = await lock_active_commitment_tournaments(db_session)
    if not locked_tournament_ids:
        return CommitmentReconciliationResult(
            terminal_released=0,
            eliminated_released=0,
            mismatched_released=0,
        )

    terminal_result = await db_session.execute(
        update(PlayerTournamentCommitment)
        .where(
            PlayerTournamentCommitment.released_at.is_(None),
            PlayerTournamentCommitment.tournament_id.in_(locked_tournament_ids),
            exists(
                select(1).where(
                    Tournament.id == PlayerTournamentCommitment.tournament_id,
                    Tournament.status.in_(("completed", "cancelled")),
                )
            ),
        )
        .values(
            released_at=now,
            release_reason="tournament_terminal_reconciled",
        )
    )
    eliminated_result = await db_session.execute(
        update(PlayerTournamentCommitment)
        .where(
            PlayerTournamentCommitment.released_at.is_(None),
            PlayerTournamentCommitment.tournament_id.in_(locked_tournament_ids),
            exists(
                select(1).where(
                    TournamentMatch.tournament_id == PlayerTournamentCommitment.tournament_id,
                    TournamentMatch.status == "completed",
                    or_(
                        TournamentMatch.home_team_id == PlayerTournamentCommitment.team_id,
                        TournamentMatch.away_team_id == PlayerTournamentCommitment.team_id,
                    ),
                    TournamentMatch.winner_team_id.is_not(None),
                    or_(
                        TournamentMatch.winner_team_id == TournamentMatch.home_team_id,
                        TournamentMatch.winner_team_id == TournamentMatch.away_team_id,
                    ),
                    TournamentMatch.winner_team_id.is_distinct_from(PlayerTournamentCommitment.team_id),
                )
            ),
        )
        .values(released_at=now, release_reason="team_eliminated_reconciled")
    )

    active_rows = (
        await db_session.execute(
            select(
                PlayerTournamentCommitment.id,
                PlayerTournamentCommitment.user_id,
                PlayerTournamentCommitment.team_id,
                PlayerTournamentCommitment.assignment_run_id,
            ).where(
                PlayerTournamentCommitment.released_at.is_(None),
                PlayerTournamentCommitment.tournament_id.in_(locked_tournament_ids),
            )
        )
    ).all()
    run_ids = sorted({str(row.assignment_run_id) for row in active_rows})
    run_state = {
        str(run_id): (str(run_status), set())
        for run_id, run_status in (
            await db_session.execute(
                select(
                    TournamentDeadlockAssignmentRun.id,
                    TournamentDeadlockAssignmentRun.status,
                ).where(TournamentDeadlockAssignmentRun.id.in_(run_ids))
            )
        ).all()
    }
    if run_ids:
        normalized_roster_rows = (
            await db_session.execute(
                select(
                    TournamentTeam.source_assignment_run_id,
                    TournamentTeamMember.user_id,
                    TournamentTeam.team_key,
                )
                .join(TournamentTeam, TournamentTeam.id == TournamentTeamMember.team_id)
                .where(TournamentTeam.source_assignment_run_id.in_(run_ids))
            )
        ).all()
        for assignment_run_id, user_id, team_key in normalized_roster_rows:
            state = run_state.get(str(assignment_run_id))
            if state is not None:
                state[1].add((str(user_id), str(team_key)))
    mismatched_ids: list[str] = []
    for row in active_rows:
        status_and_roster = run_state.get(str(row.assignment_run_id))
        if (
            status_and_roster is None
            or status_and_roster[0] != "locked"
            or (str(row.user_id), str(row.team_id)) not in status_and_roster[1]
        ):
            mismatched_ids.append(str(row.id))
    mismatched_count = 0
    if mismatched_ids:
        mismatch_result = await db_session.execute(
            update(PlayerTournamentCommitment)
            .where(PlayerTournamentCommitment.id.in_(mismatched_ids))
            .values(released_at=now, release_reason="roster_mismatch_reconciled")
        )
        mismatched_count = int(mismatch_result.rowcount or 0)

    return CommitmentReconciliationResult(
        terminal_released=int(terminal_result.rowcount or 0),
        eliminated_released=int(eliminated_result.rowcount or 0),
        mismatched_released=mismatched_count,
    )
