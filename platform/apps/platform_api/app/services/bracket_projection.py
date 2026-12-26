"""Read only the match and team columns used by a roster-free bracket."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import bindparam, select
from sqlalchemy.ext.asyncio import AsyncSession

from python_packages.platform_infra.models import TournamentMatch, TournamentTeam


class BracketSummaryMatch(NamedTuple):
    id: str
    round_number: int
    sequence_number: int
    home_team_id: str | None
    away_team_id: str | None
    home_label: str
    away_label: str
    winner_team_id: str | None
    winner_side: str | None
    home_score: int | None
    away_score: int | None
    home_source_match_id: str | None
    away_source_match_id: str | None
    status: str
    scheduled_at: datetime | None


class BracketSummaryTeam(NamedTuple):
    team_key: str
    name: str
    captain_user_id: str | None
    starter_strength: float
    starter_average_strength: float


# The tuples are the column allowlists and define the result order. Preserve
# the ordering of the full loaders, including the team seed tie-breakers.
_MATCHES = (
    select(*(getattr(TournamentMatch, name) for name in BracketSummaryMatch._fields))
    .where(TournamentMatch.tournament_id == bindparam("summary_tournament_id"))
    .order_by(TournamentMatch.round_number, TournamentMatch.sequence_number, TournamentMatch.created_at)
)
_TEAMS = (
    select(*(getattr(TournamentTeam, name) for name in BracketSummaryTeam._fields))
    .where(TournamentTeam.tournament_id == bindparam("summary_tournament_id"))
    .order_by(TournamentTeam.team_key, TournamentTeam.id)
)


async def load_bracket_summary_rows(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> tuple[list[BracketSummaryMatch], list[BracketSummaryTeam]]:
    params = {"summary_tournament_id": tournament_id}
    matches = await db_session.execute(_MATCHES, params)
    teams = await db_session.execute(_TEAMS, params)
    return [BracketSummaryMatch(*row) for row in matches], [BracketSummaryTeam(*row) for row in teams]
