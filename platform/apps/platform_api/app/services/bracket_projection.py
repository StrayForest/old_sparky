"""Ordered column projections for bracket summaries and roster refreshes."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import JSON, and_, bindparam, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.services.deadlock_ready_profiles import roster_profile_source
from python_packages.platform_domain.tournaments import format_final_round
from python_packages.platform_infra.models import (
    DeadlockProfile,
    PlayerProfile,
    TournamentDeadlockReadyVote,
    TournamentMatch,
    TournamentTeam,
    TournamentTeamMember,
    User,
)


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
    round_scheduled_at: datetime | None
    schedule_override: bool


def final_round_number(matches: Sequence[TournamentMatch | BracketSummaryMatch]) -> int | None:
    return format_final_round([match.round_number for match in matches[-3:]])


class BracketSummaryTeam(NamedTuple):
    team_key: str
    name: str
    captain_user_id: str | None
    starter_strength: float
    starter_average_strength: float


class BracketRosterTeam(NamedTuple):
    team_key: str
    name: str
    captain_user_id: str | None
    starter_strength: float
    starter_average_strength: float
    id: str


class BracketRosterMember(NamedTuple):
    team_id: str
    user_id: str
    roster_role: str
    rank: str | None
    subrank: int | None
    handle: str | None
    profile_display_name: str | None
    user_display_name: str
    avatar_asset_id: str | None
    roles: list[str] | None = None
    heroes: list[str] | None = None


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
_ROSTER_TEAMS = _TEAMS.add_columns(TournamentTeam.id)
# The composite member FK scopes team IDs to this tournament. Gameplay
# belongs to the roster, while identity and media remain live.
_MEMBERS = (
    select(
        TournamentTeamMember.team_id,
        TournamentTeamMember.user_id,
        TournamentTeamMember.roster_role,
        TournamentTeamMember.rank,
        TournamentTeamMember.subrank,
        PlayerProfile.handle,
        PlayerProfile.display_name,
        User.display_name,
        PlayerProfile.avatar_asset_id,
    )
    .select_from(TournamentTeamMember)
    .join(User, User.id == TournamentTeamMember.user_id)
    .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
    .where(TournamentTeamMember.tournament_id == bindparam("summary_tournament_id"))
    .order_by(TournamentTeamMember.team_id, TournamentTeamMember.slot_number)
)
# A missing YES leaves the snapshot key NULL. Manual and legacy rounds
# have no snapshot. Both cases use live gameplay, as the player card does.
_SOURCE = roster_profile_source(bindparam("summary_tournament_id"))
_VOTE = TournamentDeadlockReadyVote
_FROZEN = _SOURCE.c.profile_snapshot[_VOTE.user_id]
_SELECTED_MEMBERS = (
    _MEMBERS
    .outerjoin(DeadlockProfile, DeadlockProfile.user_id == PlayerProfile.user_id)
    .outerjoin(_SOURCE, true())
    .outerjoin(_VOTE, and_(
        _VOTE.round_id == _SOURCE.c.id,
        _VOTE.user_id == PlayerProfile.user_id,
        _VOTE.choice == "yes",
    ))
    .add_columns(
        func.coalesce(_FROZEN["roles"].cast(JSON), DeadlockProfile.roles),
        func.coalesce(_FROZEN["pool"].cast(JSON), DeadlockProfile.pool),
    )
)


async def load_bracket_roster_rows(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    team_key: str | None = None,
    include_gameplay: bool = False,
) -> tuple[list[BracketRosterTeam], list[BracketRosterMember]]:
    if include_gameplay and team_key is None:
        raise ValueError("Gameplay requires a selected team")
    params = {"summary_tournament_id": tournament_id}
    statement = _ROSTER_TEAMS
    if team_key is not None:
        statement = statement.where(TournamentTeam.team_key == team_key)
    teams = [BracketRosterTeam(*row) for row in await db_session.execute(statement, params)]
    if not teams:
        return [], []
    statement = _SELECTED_MEMBERS if include_gameplay else _MEMBERS
    if team_key is not None:
        statement = statement.where(TournamentTeamMember.team_id == teams[0].id)
    members = await db_session.execute(statement, params)
    return teams, [BracketRosterMember(*row) for row in members]


async def load_bracket_matches(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> list[BracketSummaryMatch]:
    matches = await db_session.execute(_MATCHES, {"summary_tournament_id": tournament_id})
    return [BracketSummaryMatch(*row) for row in matches]


async def load_bracket_team_rows(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> list[BracketSummaryTeam]:
    teams = await db_session.execute(_TEAMS, {"summary_tournament_id": tournament_id})
    return [BracketSummaryTeam(*row) for row in teams]


async def load_bracket_summary_rows(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> tuple[list[BracketSummaryMatch], list[BracketSummaryTeam]]:
    matches = await load_bracket_matches(db_session, tournament_id=tournament_id)
    return matches, await load_bracket_team_rows(db_session, tournament_id=tournament_id)
