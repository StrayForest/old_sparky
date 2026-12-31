from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, false, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from python_packages.platform_domain.tournaments import (
    TournamentWorkflowError,
    bracket_round_count,
    ensure_completed_match_reopen_allowed,
    ensure_match_schedule_allowed,
    match_title_for_round,
    strength_seed_team_ids,
)
from python_packages.platform_infra.models import (
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentMatch,
    TournamentTeam,
    new_uuid,
)


@dataclass(frozen=True, slots=True)
class BracketTeamSnapshot:
    team_id: str
    starter_strength: float
    starter_average_strength: float


def team_label(team_id: str | None) -> str:
    return f"Team {team_id}" if team_id else "TBD"


async def locked_team_snapshots(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    source_assignment_run_id: str,
) -> tuple[BracketTeamSnapshot, ...]:
    rows = (
        await db_session.scalars(
            select(TournamentTeam)
            .where(
                TournamentTeam.tournament_id == tournament_id,
                TournamentTeam.source_assignment_run_id == source_assignment_run_id,
            )
            .order_by(TournamentTeam.team_key.asc(), TournamentTeam.id.asc())
        )
    ).all()
    return _team_snapshots(rows)


def _team_snapshots(rows: Sequence[TournamentTeam]) -> tuple[BracketTeamSnapshot, ...]:
    return tuple(
        BracketTeamSnapshot(
            team_id=str(team.team_key),
            starter_strength=float(team.starter_strength or 0.0),
            starter_average_strength=float(team.starter_average_strength or 0.0),
        )
        for team in rows
    )


def automatic_opening_team_ids(
    locked_teams: tuple[BracketTeamSnapshot, ...],
) -> tuple[str, ...]:
    return strength_seed_team_ids(
        [
            {
                "team_id": team.team_id,
                "starter_strength": team.starter_strength,
            }
            for team in locked_teams
        ]
    )


async def lock_tournament_for_bracket(
    db_session: AsyncSession,
    tournament_id: str,
) -> Tournament:
    tournament = await db_session.scalar(
        select(Tournament)
        .where(Tournament.id == tournament_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if tournament is None:
        raise TournamentWorkflowError("Tournament no longer exists.")
    return tournament


def ensure_expected_revision(
    tournament: Tournament,
    expected_revision: int | None,
) -> None:
    if expected_revision is None:
        return
    if int(tournament.bracket_revision or 0) != expected_revision:
        raise TournamentWorkflowError(
            "Bracket changed in another session. Refresh it and retry."
        )


def advance_revision(tournament: Tournament) -> int:
    tournament.bracket_revision = int(tournament.bracket_revision or 0) + 1
    return tournament.bracket_revision


async def validate_schedule_change(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    match_ids: set[str],
    source_ids: set[str],
    scheduled_at: datetime | None,
    now: datetime,
) -> None:
    """All affected matches receive one time. Check their immediate neighbors together."""
    if scheduled_at is None:
        return
    rows = (await db_session.execute(
        select(TournamentMatch.id, TournamentMatch.scheduled_at).where(
            TournamentMatch.tournament_id == tournament_id,
            TournamentMatch.scheduled_at.is_not(None),
            or_(
                TournamentMatch.id.in_(source_ids),
                TournamentMatch.home_source_match_id.in_(match_ids),
                TournamentMatch.away_source_match_id.in_(match_ids),
            ),
        )
    )).all()
    ensure_match_schedule_allowed(
        scheduled_at=scheduled_at,
        now=now,
        source_scheduled_at=[row.scheduled_at for row in rows if row.id in source_ids],
        dependent_scheduled_at=[row.scheduled_at for row in rows if row.id not in source_ids],
    )


async def schedule_round(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    round_number: int,
    scheduled_at: datetime | None,
    keep_overrides: bool,
    now: datetime,
) -> int:
    """Set one round default under the tournament lock and preserve explicit exceptions."""
    target = (
        TournamentMatch.tournament_id == tournament_id,
        TournamentMatch.round_number == round_number,
    )
    # A previous application can write scheduled_at without an override flag.
    # Keep an explicit override even if a later round time happens to match it.
    keep = (
        or_(
            TournamentMatch.schedule_override,
            TournamentMatch.scheduled_at.is_distinct_from(TournamentMatch.round_scheduled_at),
        )
        if keep_overrides else false()
    )
    rows = (await db_session.execute(
        select(
            TournamentMatch.id,
            TournamentMatch.home_source_match_id,
            TournamentMatch.away_source_match_id,
            keep,
        ).where(*target).order_by(TournamentMatch.sequence_number).with_for_update()
    )).all()
    if not rows:
        return 0
    await validate_schedule_change(
        db_session,
        tournament_id=tournament_id,
        match_ids={match_id for match_id, _, _, preserve in rows if not preserve},
        source_ids={
            source for _, home, away, preserve in rows if not preserve
            for source in (home, away) if source is not None
        },
        scheduled_at=scheduled_at,
        now=now,
    )
    await db_session.execute(
        update(TournamentMatch)
        .where(*target)
        .values(
            round_scheduled_at=scheduled_at,
            schedule_override=keep,
            scheduled_at=case((keep, TournamentMatch.scheduled_at), else_=scheduled_at),
        )
        .execution_options(synchronize_session=False)
    )
    return len(rows)


async def create_full_bracket_graph(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    locked_run: TournamentDeadlockAssignmentRun,
    materialized_teams: tuple[TournamentTeam, ...] | None = None,
) -> tuple[list[TournamentMatch], list[TournamentMatch]]:
    """Ensure the complete opening-to-final bracket graph exists.

    The tournament workflow lock is the primary serialization boundary.  This
    helper is intentionally idempotent as well because the assignment lock is
    an explicit recovery surface for pre-graph legacy rosters and the worker
    may observe a run whose graph was already seeded.  Existing graph rows are
    returned without changing ``bracket_revision``; only an empty graph on a
    zero-revision tournament is allowed to create rows and advance revision.
    """
    if materialized_teams is None:
        locked_teams = await locked_team_snapshots(
            db_session,
            tournament_id=tournament.id,
            source_assignment_run_id=locked_run.id,
        )
    else:
        # The first lock just verified or flushed these rows under the same
        # tournament lock. Recovery continues to read the persisted roster.
        if any(
            team.tournament_id != tournament.id or team.source_assignment_run_id != locked_run.id
            for team in materialized_teams
        ):
            raise TournamentWorkflowError("The materialized teams do not match the locked run.")
        locked_teams = _team_snapshots(
            sorted(materialized_teams, key=lambda team: (team.team_key, team.id))
        )
    if not locked_teams:
        raise TournamentWorkflowError(
            "The locked roster has no materialized tournament teams."
        )
    ordered_team_ids = automatic_opening_team_ids(locked_teams)
    total_rounds = bracket_round_count(len(ordered_team_ids))

    existing_matches = list(
        (
            await db_session.scalars(
                select(TournamentMatch)
                .where(TournamentMatch.tournament_id == tournament.id)
                .order_by(
                    TournamentMatch.round_number.asc(),
                    TournamentMatch.sequence_number.asc(),
                    TournamentMatch.created_at.asc(),
                    TournamentMatch.id.asc(),
                )
                .with_for_update()
                .execution_options(assignment_lock_stage="matches")
            )
        ).all()
    )
    if existing_matches:
        expected_match_count = len(ordered_team_ids) - 1
        if len(existing_matches) != expected_match_count:
            raise TournamentWorkflowError(
                "The existing bracket graph is incomplete and cannot be repaired by a repeat lock."
            )
        opening_matches = [
            match for match in existing_matches if int(match.round_number) == 1
        ]
        return existing_matches, opening_matches

    if int(tournament.bracket_revision or 0) != 0:
        raise TournamentWorkflowError(
            "The bracket revision is already advanced but its graph is missing."
        )

    all_matches: list[TournamentMatch] = []
    previous_round: list[TournamentMatch] = []
    opening_round: list[TournamentMatch] = []
    opening_match_count = len(ordered_team_ids) // 2
    for index in range(opening_match_count):
        home_team_id = ordered_team_ids[index * 2]
        away_team_id = ordered_team_ids[index * 2 + 1]
        match = TournamentMatch(
            id=new_uuid(),
            tournament_id=tournament.id,
            title=match_title_for_round(
                round_number=1,
                total_rounds=total_rounds,
                sequence_number=index + 1,
            ),
            round_number=1,
            sequence_number=index + 1,
            home_label=team_label(home_team_id),
            away_label=team_label(away_team_id),
            home_team_id=home_team_id,
            away_team_id=away_team_id,
            status="scheduled",
        )
        db_session.add(match)
        all_matches.append(match)
        opening_round.append(match)
        previous_round.append(match)

    for round_number in range(2, total_rounds + 1):
        current_round: list[TournamentMatch] = []
        for index in range(len(previous_round) // 2):
            home_source = previous_round[index * 2]
            away_source = previous_round[index * 2 + 1]
            match = TournamentMatch(
                id=new_uuid(),
                tournament_id=tournament.id,
                title=match_title_for_round(
                    round_number=round_number,
                    total_rounds=total_rounds,
                    sequence_number=index + 1,
                ),
                round_number=round_number,
                sequence_number=index + 1,
                home_label=f"Winner R{home_source.round_number}M{home_source.sequence_number}",
                away_label=f"Winner R{away_source.round_number}M{away_source.sequence_number}",
                home_source_match_id=home_source.id,
                away_source_match_id=away_source.id,
                status="scheduled",
            )
            db_session.add(match)
            all_matches.append(match)
            current_round.append(match)
        previous_round = current_round

    advance_revision(tournament)
    await db_session.flush()
    return all_matches, opening_round


async def destination_match_for_source(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    source_match_id: str,
) -> TournamentMatch | None:
    return await db_session.scalar(
        select(TournamentMatch).where(
            TournamentMatch.tournament_id == tournament_id,
            or_(
                TournamentMatch.home_source_match_id == source_match_id,
                TournamentMatch.away_source_match_id == source_match_id,
            ),
        )
    )


async def propagate_match_winner(
    db_session: AsyncSession,
    *,
    match: TournamentMatch,
) -> TournamentMatch | None:
    destination = await destination_match_for_source(
        db_session,
        tournament_id=match.tournament_id,
        source_match_id=match.id,
    )
    if destination is None:
        return None
    if destination.status != "scheduled":
        raise TournamentWorkflowError(
            "The dependent match has already started and cannot accept a different winner."
        )
    if not match.winner_team_id:
        raise TournamentWorkflowError("Completed match is missing a stable winner team id.")
    winner_label = team_label(match.winner_team_id)
    if destination.home_source_match_id == match.id:
        destination.home_team_id = match.winner_team_id
        destination.home_label = winner_label
    if destination.away_source_match_id == match.id:
        destination.away_team_id = match.winner_team_id
        destination.away_label = winner_label
    return destination


async def clear_match_result_and_progression(
    db_session: AsyncSession,
    *,
    match: TournamentMatch,
    latest_round_number: int,
) -> TournamentMatch | None:
    destination = await destination_match_for_source(
        db_session,
        tournament_id=match.tournament_id,
        source_match_id=match.id,
    )
    if destination is None:
        # A manually staged later round has no source links. We cannot
        # safely identify or replace its qualifiers from team labels.
        ensure_completed_match_reopen_allowed(
            current_round_number=match.round_number,
            latest_round_number=latest_round_number,
        )
    else:
        if (
            destination.status != "scheduled"
            or destination.home_score is not None
            or destination.away_score is not None
            or destination.winner_team_id is not None
        ):
            raise TournamentWorkflowError(
                "The dependent match has already started. Reopen it before changing this result."
            )
        if destination.home_source_match_id == match.id:
            destination.home_team_id = None
            destination.home_label = (
                f"Winner R{match.round_number}M{match.sequence_number}"
            )
        if destination.away_source_match_id == match.id:
            destination.away_team_id = None
            destination.away_label = (
                f"Winner R{match.round_number}M{match.sequence_number}"
            )

    match.status = "scheduled"
    match.home_score = None
    match.away_score = None
    match.winner_side = None
    match.winner_team_id = None
    match.report_note = None
    match.reported_at = None
    match.reported_by_user_id = None
    return destination
