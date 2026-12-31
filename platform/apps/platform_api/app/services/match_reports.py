"""Apply a series score and its bracket consequences under the tournament lock."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.services.brackets import (
    clear_match_result_and_progression,
    propagate_match_winner,
)
from apps.platform_api.app.services.player_commitments import (
    PlayerCommitmentConflict,
    is_commitment_conflict,
    reactivate_team_commitments,
    release_active_commitments,
)
from apps.platform_api.app.services.tournament_workflow import (
    complete_locked_tournament_after_final_match,
    deadlock_locked_auto_assignment_run_for_tournament,
)
from python_packages.platform_domain.tournaments import (
    MatchReportResult,
    TournamentWorkflowError,
    eliminated_team_id_for_single_elimination,
)
from python_packages.platform_infra.models import Tournament, TournamentMatch


@dataclass(frozen=True, slots=True)
class MatchProgression:
    reactivated_commitments: int = 0
    released_commitments: int = 0
    eliminated_team_id: str | None = None
    tournament_completed: bool = False


def _losing_team(match: TournamentMatch) -> str:
    return eliminated_team_id_for_single_elimination(
        home_team_id=match.home_team_id,
        away_team_id=match.away_team_id,
        winner_team_id=match.winner_team_id,
    )


async def reopen_match(
    db_session: AsyncSession,
    *,
    match: TournamentMatch,
    latest_round_number: int,
    now: datetime,
) -> int:
    eliminated_team_id = _losing_team(match)
    locked_run = await deadlock_locked_auto_assignment_run_for_tournament(
        db_session, tournament_id=match.tournament_id,
    )
    if locked_run is None:
        raise TournamentWorkflowError("The locked roster for this match is missing.")
    await clear_match_result_and_progression(
        db_session, match=match, latest_round_number=latest_round_number,
    )
    try:
        return await reactivate_team_commitments(
            db_session,
            run_row=locked_run,
            team_id=eliminated_team_id,
            activated_at=now,
        )
    except (PlayerCommitmentConflict, IntegrityError) as exc:
        if isinstance(exc, IntegrityError) and not is_commitment_conflict(exc):
            raise
        await db_session.rollback()
        raise TournamentWorkflowError(
            "The result cannot be reopened because of an overlapping team commitment."
        ) from exc


async def apply_match_report(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    match: TournamentMatch,
    report: MatchReportResult,
    latest_round_number: int,
    is_final_match: bool,
    now: datetime,
    actor_user_id: str,
) -> MatchProgression:
    winner = {"home": match.home_team_id, "away": match.away_team_id}.get(report.winner_side)
    previous_winner = match.winner_team_id
    reactivated = 0
    if match.status == "completed" and previous_winner != winner:
        reactivated = await reopen_match(
            db_session, match=match, latest_round_number=latest_round_number, now=now,
        )

    match.status = report.status
    match.home_score = report.home_score
    match.away_score = report.away_score
    match.winner_side = report.winner_side
    match.winner_team_id = winner
    match.report_note = report.note
    match.reported_at = now if report.status != "scheduled" else None
    match.reported_by_user_id = actor_user_id if report.status != "scheduled" else None
    # A correction with the same winner must leave any later results and
    # commitments intact, including a loss in a subsequent round.
    if winner is None or winner == previous_winner:
        return MatchProgression(reactivated_commitments=reactivated)

    eliminated = _losing_team(match)
    await propagate_match_winner(db_session, match=match)
    if is_final_match:
        transition = await complete_locked_tournament_after_final_match(
            db_session,
            tournament=tournament,
            now=now,
            actor_user_id=actor_user_id,
            audit_payload={"final_match_id": match.id, "winner_team_id": winner},
        )
        released = transition.released_commitments
    else:
        released = await release_active_commitments(
            db_session,
            tournament_id=tournament.id,
            team_ids=[eliminated],
            released_at=now,
            release_reason="team_eliminated",
        )
    return MatchProgression(reactivated, released, eliminated, is_final_match)
