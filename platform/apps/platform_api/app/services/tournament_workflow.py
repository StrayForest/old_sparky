from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import (
    CompoundSelect,
    DateTime,
    Select,
    String,
    and_,
    any_,
    bindparam,
    case,
    cast,
    delete,
    exists,
    func,
    literal,
    select,
    text,
    update,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from apps.platform_api.app.api.schemas import (
    TournamentDeadlockReadyCheckStateResponse,
    TournamentDeadlockReadyRoundResponse,
)
from apps.platform_api.app.services.brackets import create_full_bracket_graph
from apps.platform_api.app.services.deadlock_ready_profiles import load_ready_profile_snapshot, ready_profile_read_scope
from apps.platform_api.app.services.player_commitments import (
    PlayerCommitmentConflict,
    activate_materialized_assignment,
    commitment_overlaps,
    create_assignment_commitments,
    is_commitment_conflict,
    lock_commitment_users,
    release_active_commitments,
)
from apps.platform_api.app.services.tournament_teams import (
    materialize_assignment_run_teams,
)
from python_packages.platform_domain.deadlock import (
    AutoAssignmentEngine,
    AutoAssignmentError,
    AutoAssignmentRunFreshness,
    AutoAssignmentRunWorkflowError,
    CaptainRoundEntryState,
    CaptainRoundState,
    DEADLOCK_PLAYERS_PER_TEAM,
    ReadyCheckRoundState,
    build_auto_assignment_input_fingerprint,
    build_captain_team_dream_slot_rows,
    calculate_player_strength,
    captain_priority_bucket,
    evaluate_auto_assignment_run_freshness,
    prepare_captain_round_entries,
    resolve_effective_teams_count,
    transition_auto_assignment_run_status,
    prepare_ready_check_start,
)
from python_packages.platform_domain.tournaments import (
    ExistingBracketMatchState,
    TournamentWorkflowError,
    ensure_deadlock_roster_staging_allowed,
    ensure_tournament_completion_has_final_result,
    is_solo_tournament_format,
    transition_tournament_status as domain_transition_tournament_status,
)
from python_packages.platform_infra.audit import write_audit_log
from python_packages.platform_infra.models import (
    AdminTournamentTestPlayer,
    AdminTournamentTestFixture,
    DeadlockDreamSlot,
    DeadlockProfile,
    PlayerProfile,
    PlayerTournamentCommitment,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainEntry,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentDeadlockReadyVoteCountShard,
    TournamentParticipant,
    User,
    TournamentMatch,
    TournamentTeam,
    TournamentTeamMember,
    new_uuid,
)
from python_packages.platform_infra.performance import measure_compute_block


INACTIVE_PARTICIPANT_STATUSES = ("withdrawn", "disqualified")


class TournamentStatusTransitionError(TournamentWorkflowError):
    """The requested status is not legal for the locked current state."""


class TournamentCompletionError(TournamentWorkflowError):
    """The bracket is not complete enough for a terminal completion."""


class ReadyCheckVoteWindowError(TournamentWorkflowError):
    """A Ready Check vote is outside its server-authoritative time window."""

    def __init__(self, message: str, *, relative_ms: int | None = None) -> None:
        super().__init__(message)
        self.relative_ms = relative_ms


def ensure_ready_check_vote_window(
    *,
    starts_at: datetime | None,
    ends_at: datetime | None,
    now: datetime,
) -> tuple[datetime, datetime]:
    """Validate a Ready Check vote using only the server-authoritative clock."""

    if starts_at is None or ends_at is None:
        raise ReadyCheckVoteWindowError(
            "This tournament has no scheduled Ready Check window."
        )
    normalized_starts_at = starts_at.astimezone(UTC)
    normalized_ends_at = ends_at.astimezone(UTC)
    current_time = now.astimezone(UTC)
    if normalized_ends_at <= normalized_starts_at:
        raise ReadyCheckVoteWindowError(
            "This tournament has an invalid Ready Check window."
        )
    if current_time < normalized_starts_at:
        raise ReadyCheckVoteWindowError(
            "Ready Check has not started yet.",
            relative_ms=round((current_time - normalized_starts_at).total_seconds() * 1000),
        )
    if current_time >= normalized_ends_at:
        raise ReadyCheckVoteWindowError(
            "Ready Check has ended.",
            relative_ms=round((current_time - normalized_starts_at).total_seconds() * 1000),
        )
    return normalized_starts_at, normalized_ends_at


def mark_ready_check_started(tournament: Tournament, *, now: datetime) -> None:
    """Record that this scheduled Ready Check has entered workflow processing."""

    if tournament.automation_ready_check_started_at is None:
        tournament.automation_ready_check_started_at = now.astimezone(UTC)


def mark_ready_check_closed(tournament: Tournament, *, now: datetime) -> None:
    """Make an explicit or side-effect close terminal for the current schedule."""

    mark_ready_check_started(tournament, now=now)
    if tournament.automation_ready_check_closed_at is None:
        tournament.automation_ready_check_closed_at = now.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class TournamentStatusTransition:
    tournament: Tournament
    from_status: str
    to_status: str
    released_commitments: int
    has_locked_deadlock_roster: bool


async def lock_tournament_for_workflow(
    db_session: AsyncSession,
    tournament_id: str,
) -> Tournament:
    """Lock the authoritative tournament row for every workflow writer."""

    tournament = await db_session.scalar(
        select(Tournament)
        .where(Tournament.id == tournament_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if tournament is None:
        raise TournamentWorkflowError("Tournament no longer exists.")
    return tournament


async def tournament_has_locked_deadlock_roster(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
) -> bool:
    if not is_solo_tournament_format(tournament.format_slug):
        return False
    locked_run_id = await db_session.scalar(
        select(TournamentDeadlockAssignmentRun.id)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament.id,
            TournamentDeadlockAssignmentRun.status == "locked",
        )
        .order_by(
            TournamentDeadlockAssignmentRun.locked_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.created_at.desc(),
        )
    )
    return locked_run_id is not None


async def transition_locked_tournament_status(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    next_status: str,
    now: datetime,
    actor_user_id: str | None,
    audit_action: str,
    expected_status: str | None = None,
    audit_payload: dict[str, object] | None = None,
) -> TournamentStatusTransition:
    """Apply one status transition to a row already locked by this transaction."""

    if expected_status is not None and tournament.status != expected_status:
        raise TournamentStatusTransitionError(
            f"Tournament status changed from {expected_status} before this workflow step."
        )

    has_locked_deadlock_roster = await tournament_has_locked_deadlock_roster(
        db_session,
        tournament=tournament,
    )
    current_status = tournament.status
    try:
        resolved_status = domain_transition_tournament_status(
            current_status,
            next_status,
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=has_locked_deadlock_roster,
        )
    except TournamentWorkflowError as exc:
        raise TournamentStatusTransitionError(str(exc)) from exc

    if resolved_status == "completed":
        existing_match_states = tuple(
            ExistingBracketMatchState(
                round_number=int(round_number),
                status=str(match_status),
            )
            for round_number, match_status in (
                await db_session.execute(
                    select(TournamentMatch.round_number, TournamentMatch.status).where(
                        TournamentMatch.tournament_id == tournament.id
                    )
                )
            ).all()
        )
        unfinished_matches = sum(
            1
            for match in existing_match_states
            if match.status not in ("completed", "cancelled")
        )
        if unfinished_matches:
            raise TournamentCompletionError(
                "All matches must be completed or cancelled before finishing the tournament."
            )
        try:
            ensure_tournament_completion_has_final_result(existing_match_states)
        except TournamentWorkflowError as exc:
            raise TournamentCompletionError(str(exc)) from exc

    tournament.status = resolved_status
    if resolved_status == "registration_closed":
        tournament.registration_closes_at = now

    released_commitments = 0
    if resolved_status in {"completed", "cancelled"}:
        released_commitments = await release_active_commitments(
            db_session,
            tournament_id=tournament.id,
            released_at=now,
            release_reason=(
                "tournament_completed"
                if resolved_status == "completed"
                else "tournament_cancelled"
            ),
        )

    payload: dict[str, object] = {
        "tournament_slug": tournament.slug,
        "from_status": current_status,
        "to_status": resolved_status,
        "released_commitments": released_commitments,
    }
    if audit_payload:
        payload.update(audit_payload)
    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action=audit_action,
        subject_type="tournament",
        subject_id=tournament.id,
        payload=payload,
    )
    return TournamentStatusTransition(
        tournament=tournament,
        from_status=current_status,
        to_status=resolved_status,
        released_commitments=released_commitments,
        has_locked_deadlock_roster=has_locked_deadlock_roster,
    )


async def complete_locked_tournament_after_final_match(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    now: datetime,
    actor_user_id: str | None,
    audit_payload: dict[str, object] | None = None,
) -> TournamentStatusTransition:
    """Complete a bracket while preserving the explicit lifecycle order.

    Match reports remain valid after registration closes, so a final result can
    arrive before an organizer has manually moved the tournament in progress.
    Keep that workflow legal without introducing a direct
    ``registration_closed -> completed`` transition: both transitions run on
    the already-locked tournament row and are committed by the caller as one
    transaction.
    """

    if tournament.status == "registration_closed":
        await transition_locked_tournament_status(
            db_session,
            tournament=tournament,
            next_status="in_progress",
            now=now,
            actor_user_id=actor_user_id,
            audit_action="tournament.status.auto_start",
            expected_status="registration_closed",
            audit_payload={"reason": "final_match_report"},
        )

    return await transition_locked_tournament_status(
        db_session,
        tournament=tournament,
        next_status="completed",
        now=now,
        actor_user_id=actor_user_id,
        audit_action="tournament.status.auto_complete",
        expected_status="in_progress",
        audit_payload=audit_payload,
    )


async def transition_tournament_status(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    next_status: str,
    now: datetime,
    actor_user_id: str | None,
    audit_action: str,
    expected_status: str | None = None,
    audit_payload: dict[str, object] | None = None,
) -> TournamentStatusTransition:
    """Lock and apply a status transition for API and automation callers."""

    tournament = await lock_tournament_for_workflow(db_session, tournament_id)
    return await transition_locked_tournament_status(
        db_session,
        tournament=tournament,
        next_status=next_status,
        now=now,
        actor_user_id=actor_user_id,
        audit_action=audit_action,
        expected_status=expected_status,
        audit_payload=audit_payload,
    )


@dataclass(frozen=True, slots=True)
class DeadlockAutoAssignmentInputs:
    captain_round: TournamentDeadlockCaptainRound
    captain_rows: tuple[dict[str, Any], ...]
    ready_player_rows: tuple[dict[str, Any], ...]
    dream_slot_rows: tuple[dict[str, Any], ...]
    input_fingerprint: dict[str, list[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class ReadyRoundStateSnapshot:
    response: TournamentDeadlockReadyRoundResponse
    choices_by_user_id: dict[str, str]


@dataclass(frozen=True, slots=True)
class ReadyVoteRoutePreflight:
    tournament: Tournament | ReadyVoteTournamentSnapshot
    active_round: ReadyVoteRoundSnapshot | TournamentDeadlockReadyRound | None
    has_participant: bool
    has_deadlock_profile: bool
    has_locked_roster: bool


@dataclass(frozen=True, slots=True)
class ReadyVoteRoundSnapshot:
    """Only the round fields needed by the hot vote endpoint."""

    id: int
    tournament_id: str
    status: str
    eligible_participant_count: int
    user_is_eligible: bool


@dataclass(frozen=True, slots=True)
class ReadyVoteTournamentSnapshot:
    """Columns required by the ordinary vote path, detached from the ORM."""

    id: str
    slug: str
    format_slug: str
    status: str
    admin_test_fixture: bool
    registration_closes_at: datetime | None
    ready_check_starts_at: datetime | None
    ready_check_ends_at: datetime | None
    automation_ready_check_closed_at: datetime | None


def _ready_vote_round_snapshot(
    round_row: TournamentDeadlockReadyRound,
    *,
    user_id: str,
) -> ReadyVoteRoundSnapshot:
    eligible_user_ids = round_row.eligible_user_ids or []
    return ReadyVoteRoundSnapshot(
        id=round_row.id,
        tournament_id=str(round_row.tournament_id),
        status=str(round_row.status),
        eligible_participant_count=len(eligible_user_ids),
        user_is_eligible=not eligible_user_ids or user_id in eligible_user_ids,
    )


@dataclass(frozen=True, slots=True)
class ReadyCheckReadPreflight:
    tournament: Tournament
    active_round: TournamentDeadlockReadyRound | None
    latest_round: TournamentDeadlockReadyRound | None
    has_participant: bool


async def prepare_deadlock_ready_vote(
    db_session: AsyncSession,
    *,
    slug: str,
    user_id: str,
    choice: str,
    now: datetime,
) -> ReadyVoteRoutePreflight:
    """Authorize a vote against the schedule and materialize its round.

    The automation worker may create the round first, but it is deliberately
    not part of the vote critical path. An existing active round follows the
    ordinary vote path without holding the tournament workflow lock; only a
    lazy round creation (or a necessary registration transition) serializes
    with worker/admin transitions. ``starts_at`` and ``ends_at`` remain the
    only Ready Check time boundary.
    """

    current_time = now.astimezone(UTC)
    snapshot = await ready_vote_preflight_snapshot(
        db_session,
        slug=slug,
        user_id=user_id,
    )
    tournament = snapshot.tournament
    active_round = snapshot.active_round
    has_participant = snapshot.has_participant
    has_deadlock_profile = snapshot.has_deadlock_profile
    has_locked_roster = snapshot.has_locked_roster

    ensure_ready_check_vote_window(
        starts_at=tournament.ready_check_starts_at,
        ends_at=tournament.ready_check_ends_at,
        now=current_time,
    )
    if tournament.automation_ready_check_closed_at is not None:
        raise ReadyCheckVoteWindowError("Deadlock ready-check is no longer active.")

    if not is_solo_tournament_format(tournament.format_slug):
        raise ReadyCheckVoteWindowError(
            "Deadlock workflow is available only for solo tournaments."
        )
    if not has_participant:
        return ReadyVoteRoutePreflight(
            tournament=tournament,
            active_round=None,
            has_participant=False,
            has_deadlock_profile=has_deadlock_profile,
            has_locked_roster=has_locked_roster,
        )
    if choice == "yes" and not has_deadlock_profile:
        raise ReadyCheckVoteWindowError(
            "Complete your Deadlock profile before confirming ready status."
        )

    tournament_is_locked = False
    if tournament.status == "registration_open":
        registration_closes_at = tournament.registration_closes_at
        if registration_closes_at is None or current_time < registration_closes_at.astimezone(UTC):
            raise ReadyCheckVoteWindowError("Registration is still open for this tournament.")
        tournament = await lock_tournament_for_workflow(db_session, tournament.id)
        tournament_is_locked = True
        ensure_ready_check_vote_window(
            starts_at=tournament.ready_check_starts_at,
            ends_at=tournament.ready_check_ends_at,
            now=current_time,
        )
        if tournament.automation_ready_check_closed_at is not None:
            raise ReadyCheckVoteWindowError("Deadlock ready-check is no longer active.")
        has_participant, has_deadlock_profile, has_locked_roster = await ready_vote_preflight_flags(
            db_session,
            tournament_id=tournament.id,
            user_id=user_id,
        )
        if not has_participant:
            return ReadyVoteRoutePreflight(
                tournament=tournament,
                active_round=None,
                has_participant=False,
                has_deadlock_profile=has_deadlock_profile,
                has_locked_roster=has_locked_roster,
            )
        if choice == "yes" and not has_deadlock_profile:
            raise ReadyCheckVoteWindowError(
                "Complete your Deadlock profile before confirming ready status."
            )
        if tournament.status == "registration_open":
            registration_closes_at = tournament.registration_closes_at
            if registration_closes_at is None or current_time < registration_closes_at.astimezone(UTC):
                raise ReadyCheckVoteWindowError("Registration is still open for this tournament.")
            await transition_locked_tournament_status(
                db_session,
                tournament=tournament,
                next_status="registration_closed",
                now=current_time,
                actor_user_id=None,
                audit_action="tournament.automation.registration.close_for_ready_vote",
                expected_status="registration_open",
            )

    ensure_deadlock_roster_staging_allowed(
        format_slug=tournament.format_slug,
        tournament_status=tournament.status,
        has_locked_deadlock_roster=has_locked_roster,
        action_name="Deadlock ready-check voting",
    )

    if tournament_is_locked:
        # The registration transition above may have raced with the worker's
        # round materialization.  Re-read the active round after the lock,
        # preserving the old lock/transition ordering for this uncommon path.
        active_round = None
    if active_round is None:
        active_round = await deadlock_ready_round_for_tournament(
            db_session,
            tournament_id=tournament.id,
            active_only=True,
        )
    round_was_created = False
    if active_round is None and has_participant and not tournament.admin_test_fixture:
        if not tournament_is_locked:
            tournament = await lock_tournament_for_workflow(db_session, tournament.id)
            tournament_is_locked = True
            ensure_ready_check_vote_window(
                starts_at=tournament.ready_check_starts_at,
                ends_at=tournament.ready_check_ends_at,
                now=current_time,
            )
            if tournament.automation_ready_check_closed_at is not None:
                raise ReadyCheckVoteWindowError("Deadlock ready-check is no longer active.")
            has_participant, has_deadlock_profile, has_locked_roster = await ready_vote_preflight_flags(
                db_session,
                tournament_id=tournament.id,
                user_id=user_id,
            )
            if not has_participant:
                return ReadyVoteRoutePreflight(
                    tournament=tournament,
                    active_round=None,
                    has_participant=False,
                    has_deadlock_profile=has_deadlock_profile,
                    has_locked_roster=has_locked_roster,
                )
            if choice == "yes" and not has_deadlock_profile:
                raise ReadyCheckVoteWindowError(
                    "Complete your Deadlock profile before confirming ready status."
                )
            if tournament.status == "registration_open":
                registration_closes_at = tournament.registration_closes_at
                if registration_closes_at is None or current_time < registration_closes_at.astimezone(UTC):
                    raise ReadyCheckVoteWindowError("Registration is still open for this tournament.")
                await transition_locked_tournament_status(
                    db_session,
                    tournament=tournament,
                    next_status="registration_closed",
                    now=current_time,
                    actor_user_id=None,
                    audit_action="tournament.automation.registration.close_for_ready_vote",
                    expected_status="registration_open",
                )
            ensure_deadlock_roster_staging_allowed(
                format_slug=tournament.format_slug,
                tournament_status=tournament.status,
                has_locked_deadlock_roster=has_locked_roster,
                action_name="Deadlock ready-check voting",
            )
            active_round = await deadlock_ready_round_for_tournament(
                db_session,
                tournament_id=tournament.id,
                active_only=True,
            )
    if active_round is not None:
        return ReadyVoteRoutePreflight(
            tournament=tournament,
            active_round=(
                _ready_vote_round_snapshot(active_round, user_id=user_id)
                if isinstance(active_round, TournamentDeadlockReadyRound)
                else active_round
            ),
            has_participant=has_participant,
            has_deadlock_profile=has_deadlock_profile,
            has_locked_roster=has_locked_roster,
        )
    if tournament.admin_test_fixture:
        raise ReadyCheckVoteWindowError(
            "An administrator must start Ready Check for this test tournament."
        )
    participant_user_ids = [
        str(participant_user_id)
        for participant_user_id in (
            await db_session.scalars(
                select(TournamentParticipant.user_id)
                .join(User, User.id == TournamentParticipant.user_id)
                .where(
                    TournamentParticipant.tournament_id == tournament.id,
                    TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
                    User.tournament_banned_at.is_(None),
                )
            )
        ).all()
    ]
    decision = prepare_ready_check_start(
        participant_user_ids,
        has_active_round=False,
    )
    if not decision.should_create_round:
        raise ReadyCheckVoteWindowError("No participants are available for Ready Check.")
    active_round = TournamentDeadlockReadyRound(
        tournament_id=tournament.id,
        status="active",
        eligible_user_ids=list(decision.user_ids),
        initiated_by_user_id=None,
    )
    db_session.add(active_round)
    await db_session.flush()
    round_was_created = True
    await write_audit_log(
        db_session,
        actor_user_id=user_id,
        action="tournament.deadlock.ready_check.lazy_start",
        subject_type="tournament_deadlock_ready_round",
        subject_id=str(active_round.id),
        payload={
            "tournament_slug": tournament.slug,
            "eligible_participant_count": len(decision.user_ids),
            "trigger": "ready_vote",
        },
    )

    # A vote can be the first request to observe an already-open schedule.
    # Record that workflow processing has started even when the background
    # worker has not run yet, so its later close/no-show side effects still
    # have a durable lifecycle marker to continue from.
    if active_round is not None and round_was_created:
        mark_ready_check_started(tournament, now=current_time)

    return ReadyVoteRoutePreflight(
        tournament=tournament,
        active_round=(
            _ready_vote_round_snapshot(active_round, user_id=user_id)
            if isinstance(active_round, TournamentDeadlockReadyRound)
            else active_round
        ),
        has_participant=has_participant,
        has_deadlock_profile=has_deadlock_profile,
        has_locked_roster=has_locked_roster,
    )


def participant_status_is_inactive(participant_status: str) -> bool:
    return participant_status in INACTIVE_PARTICIPANT_STATUSES


async def deadlock_ready_round_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    active_only: bool = False,
) -> TournamentDeadlockReadyRound | None:
    stmt = (
        select(TournamentDeadlockReadyRound)
        .where(TournamentDeadlockReadyRound.tournament_id == tournament_id)
        .order_by(TournamentDeadlockReadyRound.created_at.desc(), TournamentDeadlockReadyRound.id.desc())
    )
    if active_only:
        stmt = stmt.where(TournamentDeadlockReadyRound.status == "active")
    return await db_session.scalar(stmt)

async def deadlock_ready_state_round_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> tuple[TournamentDeadlockReadyRound | None, TournamentDeadlockReadyRound | None]:
    round_row = await db_session.scalar(
        select(TournamentDeadlockReadyRound)
        .where(TournamentDeadlockReadyRound.tournament_id == tournament_id)
        .order_by(
            case(
                (TournamentDeadlockReadyRound.status == "active", 0),
                else_=1,
            ),
            TournamentDeadlockReadyRound.created_at.desc(),
            TournamentDeadlockReadyRound.id.desc(),
        )
        .limit(1)
    )
    if round_row is None:
        return None, None
    if round_row.status == "active":
        return round_row, round_row
    return None, round_row


async def deadlock_ready_state_response_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    current_user_id: str,
) -> TournamentDeadlockReadyCheckStateResponse:
    """Load the visible Ready Check state with one bounded DB round-trip.

    Workspace reads already know the tournament and viewer. Keep the round
    lookup, counter-shard aggregates and viewer's own choice in one SELECT;
    the vote path still remains authoritative and invalidates the existing
    process-local state cache after a committed change.
    """

    ready_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == TournamentDeadlockReadyRound.id,
            TournamentDeadlockReadyVoteCountShard.choice == "yes",
        )
        .correlate(TournamentDeadlockReadyRound)
        .scalar_subquery()
    )
    declined_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == TournamentDeadlockReadyRound.id,
            TournamentDeadlockReadyVoteCountShard.choice == "no",
        )
        .correlate(TournamentDeadlockReadyRound)
        .scalar_subquery()
    )
    current_user_choice = (
        select(TournamentDeadlockReadyVote.choice)
        .where(
            TournamentDeadlockReadyVote.round_id == TournamentDeadlockReadyRound.id,
            TournamentDeadlockReadyVote.user_id == current_user_id,
        )
        .limit(1)
        .correlate(TournamentDeadlockReadyRound)
        .scalar_subquery()
    )
    row = (
        await db_session.execute(
            select(
                TournamentDeadlockReadyRound,
                ready_count.label("ready_count"),
                declined_count.label("declined_count"),
                current_user_choice.label("current_user_choice"),
            )
            .where(TournamentDeadlockReadyRound.tournament_id == tournament_id)
            .order_by(
                case(
                    (TournamentDeadlockReadyRound.status == "active", 0),
                    else_=1,
                ),
                TournamentDeadlockReadyRound.created_at.desc(),
                TournamentDeadlockReadyRound.id.desc(),
            )
            .limit(1)
        )
    ).first()
    if row is None:
        return TournamentDeadlockReadyCheckStateResponse(
            active_round=None,
            latest_round=None,
            state_version=0,
        )

    round_row = row[0]
    ready_count_value = row[1]
    declined_count_value = row[2]
    current_user_choice_value = row[3]
    response = TournamentDeadlockReadyRoundResponse(
        id=round_row.id,
        tournament_id=round_row.tournament_id,
        status=round_row.status,
        eligible_participant_count=len(list(round_row.eligible_user_ids or [])),
        ready_count=int(ready_count_value or 0),
        declined_count=int(declined_count_value or 0),
        initiated_by_user_id=round_row.initiated_by_user_id,
        created_at=round_row.created_at,
        closed_at=round_row.closed_at,
        current_user_choice=current_user_choice_value,
    )
    state_version = (
        int(response.id) * 1_000_000
        + int(response.ready_count) * 1_000
        + int(response.declined_count)
    )
    if round_row.status == "active":
        return TournamentDeadlockReadyCheckStateResponse(
            active_round=response,
            latest_round=response,
            state_version=state_version,
        )
    return TournamentDeadlockReadyCheckStateResponse(
        active_round=None,
        latest_round=response,
        state_version=state_version,
    )

async def deadlock_ready_check_read_preflight(
    db_session: AsyncSession,
    *,
    slug: str,
    user_id: str,
) -> ReadyCheckReadPreflight:
    ready_round = aliased(TournamentDeadlockReadyRound)
    selected_round_id = (
        select(TournamentDeadlockReadyRound.id)
        .where(TournamentDeadlockReadyRound.tournament_id == Tournament.id)
        .order_by(
            case(
                (TournamentDeadlockReadyRound.status == "active", 0),
                else_=1,
            ),
            TournamentDeadlockReadyRound.created_at.desc(),
            TournamentDeadlockReadyRound.id.desc(),
        )
        .limit(1)
        .correlate(Tournament)
        .scalar_subquery()
    )
    participant_exists = (
        select(TournamentParticipant.id)
        .join(User, User.id == TournamentParticipant.user_id)
        .where(
            TournamentParticipant.tournament_id == Tournament.id,
            TournamentParticipant.user_id == user_id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
            User.tournament_banned_at.is_(None),
        )
        .exists()
    )
    row = (
        await db_session.execute(
            select(
                Tournament,
                participant_exists.label("has_participant"),
                ready_round,
            )
            .outerjoin(ready_round, ready_round.id == selected_round_id)
            .where(Tournament.slug == slug)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    tournament = row[0]
    round_row = row[2]
    if round_row is None:
        active_round = None
        latest_round = None
    elif round_row.status == "active":
        active_round = round_row
        latest_round = round_row
    else:
        active_round = None
        latest_round = round_row
    return ReadyCheckReadPreflight(
        tournament=tournament,
        active_round=active_round,
        latest_round=latest_round,
        has_participant=bool(row.has_participant),
    )


def _ready_vote_preflight_columns(*, tournament_id: Any, user_id: str) -> tuple[Any, Any, Any]:
    participant_exists = (
        select(TournamentParticipant.id)
        .join(User, User.id == TournamentParticipant.user_id)
        .where(
            TournamentParticipant.tournament_id == tournament_id,
            TournamentParticipant.user_id == user_id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
            User.tournament_banned_at.is_(None),
        )
        .exists()
    )
    profile_exists = (
        select(DeadlockProfile.user_id)
        .where(DeadlockProfile.user_id == user_id)
        .exists()
    )
    locked_roster_exists = (
        select(TournamentDeadlockAssignmentRun.id)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status == "locked",
        )
        .exists()
    )
    return participant_exists, profile_exists, locked_roster_exists


# The hot path executes the same preflight shape for every vote.  Keep the
# expression tree immutable and bind only request values at execution time;
# rebuilding ORM expressions per request showed up in the bounded cProfile
# sample as SQLAlchemy coercion/cache-key CPU.
_READY_VOTE_PREFLIGHT_USER_ID = bindparam(
    "ready_vote_user_id",
    type_=String(36),
)
_READY_VOTE_PREFLIGHT_SLUG = bindparam(
    "ready_vote_slug",
    type_=String(255),
)
_READY_VOTE_PREFLIGHT_ROUND = aliased(TournamentDeadlockReadyRound)
(
    _ready_vote_participant_exists,
    _ready_vote_profile_exists,
    _ready_vote_locked_roster_exists,
) = _ready_vote_preflight_columns(
    tournament_id=Tournament.id,
    user_id=_READY_VOTE_PREFLIGHT_USER_ID,
)
_ready_vote_eligible_ids_jsonb = cast(
    _READY_VOTE_PREFLIGHT_ROUND.eligible_user_ids,
    postgresql.JSONB,
)
_ready_vote_eligible_count = func.coalesce(
    func.jsonb_array_length(_ready_vote_eligible_ids_jsonb),
    0,
)
_ready_vote_user_is_eligible = (
    (_ready_vote_eligible_count == 0)
    | func.jsonb_exists(
        _ready_vote_eligible_ids_jsonb,
        _READY_VOTE_PREFLIGHT_USER_ID,
    )
)
_READY_VOTE_PREFLIGHT_STATEMENT = (
    select(
        Tournament.id,
        Tournament.slug,
        Tournament.format_slug,
        Tournament.status,
        Tournament.admin_test_fixture,
        Tournament.registration_closes_at,
        Tournament.ready_check_starts_at,
        Tournament.ready_check_ends_at,
        Tournament.automation_ready_check_closed_at,
        _ready_vote_participant_exists.label("has_participant"),
        _ready_vote_profile_exists.label("has_deadlock_profile"),
        _ready_vote_locked_roster_exists.label("has_locked_roster"),
        _READY_VOTE_PREFLIGHT_ROUND.id.label("ready_round_id"),
        _READY_VOTE_PREFLIGHT_ROUND.tournament_id.label("ready_round_tournament_id"),
        _READY_VOTE_PREFLIGHT_ROUND.status.label("ready_round_status"),
        _ready_vote_eligible_count.label("eligible_participant_count"),
        _ready_vote_user_is_eligible.label("user_is_eligible"),
    )
    .outerjoin(
        _READY_VOTE_PREFLIGHT_ROUND,
        and_(
            _READY_VOTE_PREFLIGHT_ROUND.tournament_id == Tournament.id,
            _READY_VOTE_PREFLIGHT_ROUND.status == "active",
        ),
    )
    .where(Tournament.slug == _READY_VOTE_PREFLIGHT_SLUG)
    .limit(1)
)


async def ready_vote_preflight_snapshot(
    db_session: AsyncSession,
    *,
    slug: str,
    user_id: str,
) -> ReadyVoteRoutePreflight:
    """Load the common vote authorization snapshot in one DB round-trip.

    The vote endpoint is hot during a Ready Check burst. Tournament,
    participant/profile/roster flags, and the active round are independent
    reads, so keeping them in separate sequential queries unnecessarily holds
    a pool connection longer. The partial unique index on active ready rounds
    makes the outer join single-row for a tournament.
    """

    row = (
        await db_session.execute(
            _READY_VOTE_PREFLIGHT_STATEMENT,
            {
                "ready_vote_slug": slug,
                "ready_vote_user_id": user_id,
            },
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    tournament = ReadyVoteTournamentSnapshot(
        id=str(row.id),
        slug=str(row.slug),
        format_slug=str(row.format_slug),
        status=str(row.status),
        admin_test_fixture=bool(row.admin_test_fixture),
        registration_closes_at=row.registration_closes_at,
        ready_check_starts_at=row.ready_check_starts_at,
        ready_check_ends_at=row.ready_check_ends_at,
        automation_ready_check_closed_at=row.automation_ready_check_closed_at,
    )
    round_snapshot = None
    if row.ready_round_id is not None:
        round_snapshot = ReadyVoteRoundSnapshot(
            id=int(row.ready_round_id),
            tournament_id=str(row.ready_round_tournament_id),
            status=str(row.ready_round_status),
            eligible_participant_count=int(row.eligible_participant_count or 0),
            user_is_eligible=bool(row.user_is_eligible),
        )
    return ReadyVoteRoutePreflight(
        tournament=tournament,
        has_participant=bool(row.has_participant),
        has_deadlock_profile=bool(row.has_deadlock_profile),
        has_locked_roster=bool(row.has_locked_roster),
        active_round=round_snapshot,
    )


async def ready_vote_preflight_flags(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    user_id: str,
) -> tuple[bool, bool, bool]:
    participant_exists, profile_exists, locked_roster_exists = _ready_vote_preflight_columns(
        tournament_id=tournament_id,
        user_id=user_id,
    )
    flags = (
        await db_session.execute(
            select(
                participant_exists.label("has_participant"),
                profile_exists.label("has_deadlock_profile"),
                locked_roster_exists.label("has_locked_roster"),
            )
        )
    ).one()
    return (
        bool(flags.has_participant),
        bool(flags.has_deadlock_profile),
        bool(flags.has_locked_roster),
    )


# PostgreSQL's dialect-specific INSERT ... ON CONFLICT construct opts out of
# SQLAlchemy's compiler cache.  Keep the exact statement shape as a typed,
# cacheable TextClause so accepted votes do not rebuild the same INSERT AST on
# every request.  The endpoint still uses AsyncSession.scalar, preserving one
# checkout and the caller-owned transaction boundary.
_READY_VOTE_UPSERT_STATEMENT = text(
    """
    INSERT INTO platform.tournament_deadlock_ready_votes
        (id, round_id, user_id, choice, responded_at)
    VALUES (
        :ready_vote_id,
        :ready_vote_round_id,
        :ready_vote_user_id,
        :ready_vote_choice,
        :ready_vote_responded_at
    )
    ON CONFLICT ON CONSTRAINT uq_tournament_deadlock_ready_votes_round_user
    DO UPDATE SET
        choice = :ready_vote_choice,
        responded_at = :ready_vote_responded_at,
        updated_at = :ready_vote_responded_at
    WHERE platform.tournament_deadlock_ready_votes.choice <> :ready_vote_choice
    RETURNING id
    """
).bindparams(
    bindparam("ready_vote_id", type_=String(36)),
    bindparam("ready_vote_round_id"),
    bindparam("ready_vote_user_id", type_=String(36)),
    bindparam("ready_vote_choice", type_=String(10)),
    bindparam("ready_vote_responded_at", type_=DateTime(timezone=True)),
)


async def upsert_deadlock_ready_vote(
    db_session: AsyncSession,
    *,
    round_id: int,
    user_id: str,
    choice: str,
    responded_at: datetime,
) -> bool:
    changed_vote_id = await db_session.scalar(
        _READY_VOTE_UPSERT_STATEMENT,
        {
            "ready_vote_id": new_uuid(),
            "ready_vote_round_id": round_id,
            "ready_vote_user_id": user_id,
            "ready_vote_choice": choice,
            "ready_vote_responded_at": responded_at,
        },
    )
    return changed_vote_id is not None

async def serialize_deadlock_ready_round(
    db_session: AsyncSession,
    round_row: TournamentDeadlockReadyRound,
    *,
    current_user_id: str | None = None,
) -> TournamentDeadlockReadyRoundResponse:
    ready_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == round_row.id,
            TournamentDeadlockReadyVoteCountShard.choice == "yes",
        )
        .scalar_subquery()
    )
    declined_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == round_row.id,
            TournamentDeadlockReadyVoteCountShard.choice == "no",
        )
        .scalar_subquery()
    )
    columns = [
        ready_count.label("ready_count"),
        declined_count.label("declined_count"),
    ]
    if current_user_id is not None:
        columns.append(
            (
                select(TournamentDeadlockReadyVote.choice)
                .where(
                    TournamentDeadlockReadyVote.round_id == round_row.id,
                    TournamentDeadlockReadyVote.user_id == current_user_id,
                )
                .limit(1)
                .scalar_subquery()
            ).label("current_user_choice")
        )
    aggregate_row = (await db_session.execute(select(*columns))).one()
    ready_count = aggregate_row[0]
    declined_count = aggregate_row[1]
    current_user_choice = aggregate_row[2] if current_user_id is not None else None
    return TournamentDeadlockReadyRoundResponse(
        id=round_row.id,
        tournament_id=round_row.tournament_id,
        status=round_row.status,
        eligible_participant_count=len(list(round_row.eligible_user_ids or [])),
        ready_count=int(ready_count or 0),
        declined_count=int(declined_count or 0),
        initiated_by_user_id=round_row.initiated_by_user_id,
        created_at=round_row.created_at,
        closed_at=round_row.closed_at,
        current_user_choice=current_user_choice,
    )

async def build_deadlock_ready_round_state_snapshot(
    db_session: AsyncSession,
    round_row: TournamentDeadlockReadyRound,
) -> ReadyRoundStateSnapshot:
    vote_rows = await db_session.execute(
        select(
            TournamentDeadlockReadyVote.user_id,
            TournamentDeadlockReadyVote.choice,
        ).where(TournamentDeadlockReadyVote.round_id == round_row.id)
    )
    choices_by_user_id = {
        str(row.user_id): str(row.choice)
        for row in vote_rows
    }
    ready_count = sum(1 for choice in choices_by_user_id.values() if choice == "yes")
    declined_count = sum(1 for choice in choices_by_user_id.values() if choice == "no")
    return ReadyRoundStateSnapshot(
        response=TournamentDeadlockReadyRoundResponse(
            id=round_row.id,
            tournament_id=round_row.tournament_id,
            status=round_row.status,
            eligible_participant_count=len(list(round_row.eligible_user_ids or [])),
            ready_count=ready_count,
            declined_count=declined_count,
            initiated_by_user_id=round_row.initiated_by_user_id,
            created_at=round_row.created_at,
            closed_at=round_row.closed_at,
            current_user_choice=None,
        ),
        choices_by_user_id=choices_by_user_id,
    )

async def deadlock_closed_ready_round_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> TournamentDeadlockReadyRound | None:
    return await db_session.scalar(
        select(TournamentDeadlockReadyRound)
        .where(
            TournamentDeadlockReadyRound.tournament_id == tournament_id,
            TournamentDeadlockReadyRound.status == "closed",
        )
        .order_by(TournamentDeadlockReadyRound.created_at.desc(), TournamentDeadlockReadyRound.id.desc())
    )

async def deadlock_captain_round_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    active_only: bool = False,
) -> TournamentDeadlockCaptainRound | None:
    stmt = (
        select(TournamentDeadlockCaptainRound)
        .where(TournamentDeadlockCaptainRound.tournament_id == tournament_id)
        .order_by(TournamentDeadlockCaptainRound.created_at.desc(), TournamentDeadlockCaptainRound.id.desc())
    )
    if active_only:
        stmt = stmt.where(TournamentDeadlockCaptainRound.status == "active")
    return await db_session.scalar(stmt)

async def deadlock_finalized_captain_round_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> TournamentDeadlockCaptainRound | None:
    return await db_session.scalar(
        select(TournamentDeadlockCaptainRound)
        .where(
            TournamentDeadlockCaptainRound.tournament_id == tournament_id,
            TournamentDeadlockCaptainRound.status == "finalized",
        )
        .order_by(
            TournamentDeadlockCaptainRound.finalized_at.desc(),
            TournamentDeadlockCaptainRound.id.desc(),
        )
    )


def _captain_entries_stmt(round_id: int, *columns: Any, for_update: bool = False) -> Select:
    stmt = (
        select(*columns)
        .where(TournamentDeadlockCaptainEntry.round_id == round_id)
        .order_by(
            TournamentDeadlockCaptainEntry.offer_order.asc(),
            TournamentDeadlockCaptainEntry.created_at.asc(),
        )
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(
            populate_existing=True, assignment_lock_stage="captains"
        )
    return stmt


async def deadlock_captain_entries_for_round(
    db_session: AsyncSession,
    *,
    round_id: int,
    for_update: bool = False,
) -> list[TournamentDeadlockCaptainEntry]:
    stmt = _captain_entries_stmt(round_id, TournamentDeadlockCaptainEntry, for_update=for_update)
    return (await db_session.scalars(stmt)).all()


def _has_local_captain_entries(db_session: AsyncSession) -> bool:
    # Keep ORM autoflush and identity refresh behavior for callers already
    # working with entries, including expired objects and pending additions.
    return (
        any(key[0] is TournamentDeadlockCaptainEntry for key in db_session.identity_map.keys())
        or any(isinstance(row, TournamentDeadlockCaptainEntry) for row in db_session.new)
    )


async def prune_participant_from_active_ready_round(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    user_id: str,
    actor_user_id: str,
    now: datetime,
    participant_status: str,
) -> TournamentDeadlockReadyRound | None:
    active_round, latest_round = await deadlock_ready_state_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    round_row = active_round or latest_round
    if round_row is None:
        return None

    vote_rows = (
        await db_session.scalars(
            select(TournamentDeadlockReadyVote).where(
                TournamentDeadlockReadyVote.round_id == round_row.id
            )
        )
    ).all()
    round_state = ReadyCheckRoundState.active(
        round_id=round_row.id,
        eligible_user_ids=list(round_row.eligible_user_ids or []),
        votes=[
            {"user_id": row.user_id, "choice": row.choice}
            for row in vote_rows
        ],
    )
    if round_row.status != "active":
        round_state = round_state.close(status=round_row.status)
    next_state = round_state.exclude_user(user_id)
    if next_state == round_state:
        return None

    round_row.status = next_state.status
    round_row.eligible_user_ids = list(next_state.eligible_user_ids)
    if next_state.status != "active":
        round_row.closed_at = round_row.closed_at or now
        if active_round is not None:
            mark_ready_check_closed(tournament, now=now)
    await db_session.execute(
        delete(TournamentDeadlockReadyVote).where(
            TournamentDeadlockReadyVote.round_id == round_row.id,
            TournamentDeadlockReadyVote.user_id == user_id,
        )
    )
    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="tournament.deadlock.ready_check.exclude_participant",
        subject_type="tournament_deadlock_ready_round",
        subject_id=str(round_row.id),
        payload={
            "tournament_slug": tournament.slug,
            "user_id": user_id,
            "participant_status": participant_status,
            "round_status": round_row.status,
            "eligible_participant_count": len(round_row.eligible_user_ids or []),
        },
    )
    return round_row

async def prune_participant_from_active_captain_round(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    user_id: str,
    actor_user_id: str,
    now: datetime,
    participant_status: str,
) -> TournamentDeadlockCaptainRound | None:
    active_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_round is None:
        return None

    entry_rows = await deadlock_captain_entries_for_round(
        db_session,
        round_id=active_round.id,
        for_update=True,
    )
    round_state = CaptainRoundState.active(
        round_id=active_round.id,
        teams_count=active_round.teams_count,
        entries=[
            {
                "user_id": row.user_id,
                "offer_order": row.offer_order,
                "state": row.state,
                "assigned_team_id": row.assigned_team_id,
            }
            for row in entry_rows
        ],
    )
    next_state = round_state.exclude_user(user_id)
    if next_state == round_state:
        return None

    next_entries_by_user_id = {entry.user_id: entry for entry in next_state.entries}
    for row in entry_rows:
        if row.user_id == user_id:
            await db_session.execute(
                delete(TournamentDeadlockCaptainEntry).where(
                    TournamentDeadlockCaptainEntry.id == row.id
                )
            )
            continue
        next_entry = next_entries_by_user_id[row.user_id]
        if row.state != next_entry.state and next_entry.state == "cancelled":
            row.responded_at = now
        row.state = next_entry.state
        row.assigned_team_id = next_entry.assigned_team_id

    active_round.status = next_state.status
    active_round.closed_at = now if next_state.status != "active" else None
    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="tournament.deadlock.captain_round.exclude_participant",
        subject_type="tournament_deadlock_captain_round",
        subject_id=str(active_round.id),
        payload={
            "tournament_slug": tournament.slug,
            "user_id": user_id,
            "participant_status": participant_status,
            "round_status": active_round.status,
            "candidate_count": next_state.candidate_count,
            "accepted_count": next_state.accepted_count,
            "offered_count": next_state.offered_count,
        },
    )
    return active_round


def _available_for_tournament(tournament_id: str) -> Any:
    return ~exists(
        select(1).where(
            PlayerTournamentCommitment.user_id == User.id,
            PlayerTournamentCommitment.released_at.is_(None),
            commitment_overlaps(PlayerTournamentCommitment, tournament_id),
        )
    )


async def deadlock_ready_candidate_rows_for_round(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    round_id: int,
) -> list[dict[str, object]]:
    test_tournament = await db_session.scalar(
        select(Tournament.admin_test_fixture).where(Tournament.id == tournament_id)
    )
    if test_tournament:
        rows = await db_session.execute(
            select(
                User.id.label("user_id"),
                func.coalesce(PlayerProfile.display_name, User.display_name).label("display_name"),
                DeadlockProfile.rank,
                DeadlockProfile.subrank,
                DeadlockProfile.playtime,
                DeadlockProfile.captain_priority,
                AdminTournamentTestPlayer.user_id.is_not(None).label("is_test_fake"),
            )
            .select_from(TournamentParticipant)
            .join(User, User.id == TournamentParticipant.user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .join(DeadlockProfile, DeadlockProfile.user_id == User.id)
            .outerjoin(AdminTournamentTestPlayer, AdminTournamentTestPlayer.user_id == User.id)
            .where(
                TournamentParticipant.tournament_id == tournament_id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
                User.tournament_banned_at.is_(None),
                _available_for_tournament(tournament_id),
            )
            .order_by(AdminTournamentTestPlayer.user_id.is_not(None), User.id)
        )
        return [dict(row._mapping) for row in rows]

    players = await _regular_assignment_players(db_session, tournament_id, round_id)
    return [
        {
            "user_id": player["user_id"],
            "display_name": player["username"],
            "rank": player["rank"],
            "subrank": player["subrank"],
            "playtime": player["playtime"],
            "captain_priority": player["captain_priority"],
        }
        for player in players
    ]


def prepare_deadlock_captain_candidate_rows(
    rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    prepared_rows: list[dict[str, object]] = []
    for row in rows:
        rank = row.get("rank")
        subrank = row.get("subrank")
        playtime = row.get("playtime")
        prepared_row = dict(row)
        prepared_row["user_id"] = str(row["user_id"])
        prepared_row["captain_priority_bucket"] = captain_priority_bucket(
            str(rank) if rank is not None else None,
            str(row["captain_priority"]) if row.get("captain_priority") is not None else None,
        )
        prepared_row["strength"] = (
            calculate_player_strength(str(rank), int(subrank), str(playtime))
            if rank is not None and subrank is not None and playtime is not None
            else 0.0
        )
        prepared_rows.append(prepared_row)
    return prepared_rows


def fixture_captain_user_ids(rows: list[dict[str, object]], teams_count: int) -> set[str]:
    humans = sorted(str(row["user_id"]) for row in rows if not row.get("is_test_fake"))
    return set(humans[:teams_count])


async def _assigned_captain_teams(
    db_session: AsyncSession,
    *,
    captain_round: TournamentDeadlockCaptainRound,
) -> dict[str, str]:
    if _has_local_captain_entries(db_session):
        entries = await deadlock_captain_entries_for_round(db_session, round_id=captain_round.id)
        entry_rows = [(row.user_id, row.offer_order, row.state, row.assigned_team_id) for row in entries]
    else:
        entry = TournamentDeadlockCaptainEntry
        statement = _captain_entries_stmt(
            captain_round.id, entry.user_id, entry.offer_order, entry.state, entry.assigned_team_id,
        )
        entry_rows = (await db_session.execute(statement)).all()
    team_ids_by_user_id = {
        user_id: team_id or str(order)
        for user_id, order, state, team_id in entry_rows
        if state == "assigned" or team_id is not None
    }
    if not team_ids_by_user_id:
        team_ids_by_user_id = {
            row[0]: str(index)
            for index, row in enumerate(entry_rows[:captain_round.teams_count], start=1)
        }
    return team_ids_by_user_id


async def _fixture_captain_rows(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    team_ids_by_user_id: dict[str, str],
) -> list[dict[str, object]]:
    rows = await db_session.execute(
        select(
            User.id.label("user_id"),
            func.coalesce(PlayerProfile.display_name, User.display_name).label("username"),
            DeadlockProfile.rank,
            DeadlockProfile.subrank,
            DeadlockProfile.playtime,
            DeadlockProfile.pool,
            DeadlockProfile.roles,
            PlayerProfile.captain_team_name.label("team_name"),
        )
        .select_from(User)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        .join(DeadlockProfile, DeadlockProfile.user_id == User.id)
        .where(
            User.id.in_(list(team_ids_by_user_id)),
            _available_for_tournament(tournament_id),
        )
    )
    prepared_rows = []
    for row in rows:
        prepared_row = dict(row._mapping)
        prepared_row["team_id"] = team_ids_by_user_id[str(prepared_row["user_id"])]
        prepared_rows.append(prepared_row)
    return prepared_rows

async def deadlock_ready_player_rows_for_assignment(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    source_ready_round_id: int,
    exclude_user_ids: list[str],
) -> list[dict[str, object]]:
    test_tournament = await db_session.scalar(
        select(Tournament.admin_test_fixture).where(Tournament.id == tournament_id)
    )
    if test_tournament:
        assigned = set(exclude_user_ids)
        human_rows = await db_session.execute(
            select(
                User.id.label("user_id"),
                func.coalesce(PlayerProfile.display_name, User.display_name).label("username"),
                DeadlockProfile.rank,
                DeadlockProfile.subrank,
                DeadlockProfile.playtime,
                DeadlockProfile.pool,
                DeadlockProfile.roles,
            )
            .select_from(TournamentParticipant)
            .join(User, User.id == TournamentParticipant.user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .join(DeadlockProfile, DeadlockProfile.user_id == User.id)
            .outerjoin(AdminTournamentTestPlayer, AdminTournamentTestPlayer.user_id == User.id)
            .where(
                TournamentParticipant.tournament_id == tournament_id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
                User.tournament_banned_at.is_(None),
                AdminTournamentTestPlayer.user_id.is_(None),
                User.id.not_in(assigned) if assigned else text("true"),
                _available_for_tournament(tournament_id),
            )
            .order_by(User.id)
        )
        humans = [dict(row._mapping) for row in human_rows]
        required = max(0, int((await db_session.scalar(select(Tournament.teams_count).where(Tournament.id == tournament_id)) or 0) * 7) - len(exclude_user_ids) - len(humans))
        fake_rows = await db_session.execute(
            select(
                User.id.label("user_id"),
                func.coalesce(PlayerProfile.display_name, User.display_name).label("username"),
                DeadlockProfile.rank,
                DeadlockProfile.subrank,
                DeadlockProfile.playtime,
                DeadlockProfile.pool,
                DeadlockProfile.roles,
            )
            .select_from(AdminTournamentTestPlayer)
            .join(User, User.id == AdminTournamentTestPlayer.user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .join(DeadlockProfile, DeadlockProfile.user_id == User.id)
            .join(TournamentParticipant, TournamentParticipant.user_id == User.id)
            .where(
                AdminTournamentTestPlayer.fixture_id == select(AdminTournamentTestFixture.id).where(
                    AdminTournamentTestFixture.tournament_id == tournament_id
                ).scalar_subquery(),
                TournamentParticipant.tournament_id == tournament_id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
                User.tournament_banned_at.is_(None),
                User.id.not_in(assigned) if assigned else text("true"),
                _available_for_tournament(tournament_id),
            )
            .order_by(User.id)
            .limit(required)
        )
        return humans + [dict(row._mapping) for row in fake_rows]

    excluded = set(exclude_user_ids)
    players = await _regular_assignment_players(db_session, tournament_id, source_ready_round_id)
    return [
        {key: player[key] for key in ("user_id", "username", "rank", "subrank", "playtime", "pool", "roles")}
        for player in players if player["user_id"] not in excluded
    ]


def _active_ready_ids(tournament_id: str, round_id: int) -> CompoundSelect:
    # Read each tournament-local set independently. A join can rescan every
    # vote for each participant when the planner underestimates the round.
    yes_votes = select(TournamentDeadlockReadyVote.user_id).where(
        TournamentDeadlockReadyVote.round_id == round_id,
        TournamentDeadlockReadyVote.choice == "yes",
    )
    participants = select(TournamentParticipant.user_id).where(
        TournamentParticipant.tournament_id == tournament_id,
        TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
    )
    return yes_votes.intersect(participants)


def _ready_users(tournament_id: str, round_id: int) -> Select:
    ready = _active_ready_ids(tournament_id, round_id).subquery()
    return (
        select(User.id.label("user_id"))
        .join(ready, ready.c.user_id == User.id)
        .where(User.tournament_banned_at.is_(None))
    )


def _available_assignment_players(
    tournament_id: str, source_ready_round_id: int, *, frozen: bool = False
) -> Select:
    # Re-evaluate the ID set and availability in one fresh statement after
    # a lock wait. Do not reuse the pre-lock user list for these decisions.
    query = (
        _ready_users(tournament_id, source_ready_round_id)
        .add_columns(func.coalesce(PlayerProfile.display_name, User.display_name).label("username"))
        .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        .where(User.status == "active", _available_for_tournament(tournament_id))
    )
    if frozen:
        return query
    return query.join(DeadlockProfile, DeadlockProfile.user_id == User.id).add_columns(
        DeadlockProfile.rank,
        DeadlockProfile.subrank,
        DeadlockProfile.playtime,
        DeadlockProfile.pool,
        DeadlockProfile.roles,
    )


async def _regular_assignment_players(
    db_session: AsyncSession,
    tournament_id: str,
    round_id: int,
) -> list[dict[str, Any]]:
    snapshot = await load_ready_profile_snapshot(
        db_session, tournament_id=tournament_id, round_id=round_id
    )
    query = _available_assignment_players(
        tournament_id, round_id, frozen=snapshot is not None
    ).add_columns(PlayerProfile.captain_team_name).order_by(User.id).execution_options(
        assignment_lock_stage="eligible"
    )
    if snapshot is None:
        rows = await db_session.execute(query.add_columns(DeadlockProfile.captain_priority))
        return [dict(row._mapping) for row in rows]

    # Missing at close means ineligible for this round, even if a player
    # creates a profile later. A removed live profile cannot erase a snapshot.
    rows = await db_session.execute(query)
    return [
        {**row._mapping, **snapshot[row.user_id]}
        for row in rows if row.user_id in snapshot
    ]


async def deadlock_ready_user_ids_for_round(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    round_id: int,
) -> tuple[str, ...]:
    user_ids = await db_session.scalars(_ready_users(tournament_id, round_id).order_by(User.id))
    return tuple(str(user_id) for user_id in user_ids)


async def _lock_assignment_candidates(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    round_id: int,
) -> None:
    snapshot = await load_ready_profile_snapshot(
        db_session, tournament_id=tournament.id, round_id=round_id
    )
    # Vote writers lock User. A YES admitted before close can commit during
    # this wait, so lock the entire active frozen cohort in one stable order.
    # Account status and bans may change during the wait. Check both only
    # in the fresh selection query, never as predicates on the lock set.
    query = (
        select(User.id)
        .join(TournamentParticipant, TournamentParticipant.user_id == User.id)
        .where(
            TournamentParticipant.tournament_id == tournament.id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
        )
    )
    if snapshot is not None:
        # A single array parameter also covers the largest supported bracket.
        query = query.where(User.id == any_(cast(list(snapshot), postgresql.ARRAY(String(36)))))
    elif not tournament.admin_test_fixture:
        # Legacy rounds lock YES voters. Manual fixtures additionally include
        # prepared post-close registrants who never cast a vote.
        legacy_voters = select(TournamentDeadlockReadyVote.user_id).where(
            TournamentDeadlockReadyVote.round_id == round_id,
            TournamentDeadlockReadyVote.choice == "yes",
        )
        query = query.where(User.id.in_(legacy_voters))
    await db_session.execute(
        query.order_by(User.id).with_for_update(of=User).execution_options(assignment_lock_stage="users")
    )


async def _reconcile_captain_entries(
    db_session: AsyncSession,
    *,
    captain_round: TournamentDeadlockCaptainRound,
    candidate_rows: list[dict[str, object]],
    now: datetime,
    manual_fixture: bool = False,
) -> tuple[tuple[str, ...], dict[str, str]]:
    required_players = int(captain_round.teams_count) * DEADLOCK_PLAYERS_PER_TEAM
    if len(candidate_rows) < required_players:
        if manual_fixture:
            raise TournamentWorkflowError(
                "Not enough available fixture players to fill every requested team. "
                f"required={required_players} available={len(candidate_rows)}"
            )
        try:
            captain_round.teams_count = resolve_effective_teams_count(
                requested_teams_count=captain_round.teams_count,
                ready_player_count=len(candidate_rows),
            )
        except ValueError as exc:
            raise TournamentWorkflowError(str(exc)) from exc

    prepared_entries = prepare_captain_round_entries(
        prepare_deadlock_captain_candidate_rows(candidate_rows),
        captain_round.teams_count,
        auto_assign=True,
        required_captain_user_ids=(
            fixture_captain_user_ids(candidate_rows, captain_round.teams_count) if manual_fixture else None
        ),
    )
    unavailable_user_ids, unchanged_captain_ids = await _apply_prepared_captains(
        db_session, captain_round, prepared_entries, now, manual_fixture=manual_fixture,
    )
    captain_round.status = "finalized"
    captain_round.closed_at = captain_round.closed_at or now
    captain_round.finalized_at = captain_round.finalized_at or now
    await db_session.flush()
    if unchanged_captain_ids:
        # All entries are already locked. Preserve the response timestamp
        # refresh with one UPDATE instead of one execution per captain.
        await db_session.execute(
            update(TournamentDeadlockCaptainEntry)
            .where(
                TournamentDeadlockCaptainEntry.round_id == captain_round.id,
                TournamentDeadlockCaptainEntry.id.in_(unchanged_captain_ids),
            )
            .values(responded_at=now)
            .execution_options(synchronize_session="evaluate")
        )
    assigned_teams = {
        entry.user_id: entry.assigned_team_id
        for entry in prepared_entries
        if entry.assigned_team_id is not None
    }
    return tuple(sorted(unavailable_user_ids)), assigned_teams


async def _apply_prepared_captains(
    db_session: AsyncSession,
    captain_round: TournamentDeadlockCaptainRound,
    prepared_entries: tuple[CaptainRoundEntryState, ...],
    now: datetime,
    *,
    manual_fixture: bool,
) -> tuple[list[str], list[str]]:
    if (
        not manual_fixture and captain_round.status == "finalized"
        and not _has_local_captain_entries(db_session)
    ):
        entry = TournamentDeadlockCaptainEntry
        statement = _captain_entries_stmt(
            captain_round.id, entry.id, entry.user_id, entry.offer_order, entry.state,
            entry.assigned_team_id, entry.responded_at, for_update=True,
        )
        locked = (await db_session.execute(statement)).all()
        # Compare the entire freshly ranked cohort. An old response on a
        # queued entry also needs repair even if the assignments match.
        if len(locked) == len(prepared_entries):
            refresh = []
            for row, expected in zip(locked, prepared_entries, strict=True):
                entry_id, user_id, order, state, team_id, responded_at = row
                if (
                    user_id != expected.user_id or order != expected.offer_order
                    or state != expected.state or team_id != expected.assigned_team_id
                    or (state != "assigned" and responded_at is not None)
                ):
                    break
                if state == "assigned" and responded_at != now:
                    refresh.append(entry_id)
            else:
                return [], refresh

    # A mismatch uses the original ordered ORM writer under the same locks.
    prepared_by_user_id = {entry.user_id: entry for entry in prepared_entries}
    entry_rows = await deadlock_captain_entries_for_round(
        db_session,
        round_id=captain_round.id,
        for_update=True,
    )
    existing_by_user_id = {row.user_id: row for row in entry_rows}
    unavailable_user_ids: list[str] = []
    unchanged_captain_ids = []
    for row in entry_rows:
        prepared = prepared_by_user_id.get(row.user_id)
        if prepared is None:
            unavailable_user_ids.append(row.user_id)
            row.state = "cancelled"
            row.assigned_team_id = None
            row.responded_at = now
            continue
        if (
            row.state == prepared.state == "assigned"
            and row.assigned_team_id == prepared.assigned_team_id
            and row.offer_order == prepared.offer_order
        ):
            if row.responded_at != now:
                unchanged_captain_ids.append(row.id)
            continue
        row.offer_order = prepared.offer_order
        row.state = prepared.state
        row.assigned_team_id = prepared.assigned_team_id
        row.responded_at = now if prepared.state == "assigned" else None

    for prepared in prepared_entries:
        if prepared.user_id in existing_by_user_id:
            continue
        db_session.add(
            TournamentDeadlockCaptainEntry(
                round_id=captain_round.id,
                user_id=prepared.user_id,
                offer_order=prepared.offer_order,
                state=prepared.state,
                assigned_team_id=prepared.assigned_team_id,
                responded_at=now if prepared.state == "assigned" else None,
            )
        )

    return unavailable_user_ids, unchanged_captain_ids


async def deadlock_auto_assignment_run_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> TournamentDeadlockAssignmentRun | None:
    return await db_session.scalar(
        select(TournamentDeadlockAssignmentRun)
        .where(TournamentDeadlockAssignmentRun.tournament_id == tournament_id)
        .order_by(
            TournamentDeadlockAssignmentRun.created_at.desc(),
            TournamentDeadlockAssignmentRun.id.desc(),
        )
    )

async def deadlock_published_auto_assignment_run_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> TournamentDeadlockAssignmentRun | None:
    return await db_session.scalar(
        select(TournamentDeadlockAssignmentRun)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status.in_(("published", "locked")),
        )
        .order_by(
            TournamentDeadlockAssignmentRun.locked_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.published_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.created_at.desc(),
        )
    )

async def supersede_published_deadlock_assignment_run_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    replacement_run_id: str | None = None,
) -> TournamentDeadlockAssignmentRun | None:
    current_published = await deadlock_published_auto_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament_id,
    )
    if current_published is None or current_published.id == replacement_run_id:
        return current_published
    if current_published.status == "locked":
        raise TournamentWorkflowError(
            "The currently published roster is locked and cannot be replaced."
        )
    try:
        current_published.status = transition_auto_assignment_run_status(
            current_published.status,
            "superseded",
        )
    except AutoAssignmentRunWorkflowError as exc:
        raise TournamentWorkflowError(str(exc)) from exc
    return current_published


async def deadlock_auto_assignment_state_runs_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> tuple[TournamentDeadlockAssignmentRun | None, TournamentDeadlockAssignmentRun | None]:
    latest_id = (
        select(TournamentDeadlockAssignmentRun.id)
        .where(TournamentDeadlockAssignmentRun.tournament_id == tournament_id)
        .order_by(
            TournamentDeadlockAssignmentRun.created_at.desc(),
            TournamentDeadlockAssignmentRun.id.desc(),
        )
        .limit(1)
        .scalar_subquery()
    )
    published_id = (
        select(TournamentDeadlockAssignmentRun.id)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status.in_(("published", "locked")),
        )
        .order_by(
            TournamentDeadlockAssignmentRun.locked_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.published_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.created_at.desc(),
        )
        .limit(1)
        .scalar_subquery()
    )
    latest_run = aliased(TournamentDeadlockAssignmentRun)
    published_run = aliased(TournamentDeadlockAssignmentRun)
    anchor = select(literal(1).label("anchor")).subquery()
    row = (
        await db_session.execute(
            select(latest_run, published_run)
            .select_from(anchor)
            .outerjoin(latest_run, latest_run.id == latest_id)
            .outerjoin(published_run, published_run.id == published_id)
        )
    ).first()
    if row is None:
        return None, None
    return row[0], row[1]

async def deadlock_locked_auto_assignment_run_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> TournamentDeadlockAssignmentRun | None:
    return await db_session.scalar(
        select(TournamentDeadlockAssignmentRun)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status == "locked",
        )
        .order_by(
            TournamentDeadlockAssignmentRun.locked_at.desc().nullslast(),
            TournamentDeadlockAssignmentRun.created_at.desc(),
        )
    )

async def lock_deadlock_assignment_run_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    run_id: str,
) -> TournamentDeadlockAssignmentRun | None:
    """Lock one assignment run after its tournament aggregate is locked."""

    return await db_session.scalar(
        select(TournamentDeadlockAssignmentRun)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.id == run_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True, assignment_lock_stage="run")
    )


def deadlock_auto_assignment_stale_reason_text(reason: str) -> str:
    if reason == "captain_round_changed":
        return "captain teams changed after this run was generated"
    if reason == "ready_round_changed":
        return "the source ready-check round changed after this run was generated"
    if reason == "captains_changed":
        return "captain profile inputs no longer match this run"
    if reason == "ready_players_changed":
        return "ready-player inputs no longer match this run"
    if reason == "dream_slots_changed":
        return "captain dream-slot templates changed after this run was generated"
    if reason == "captain_round_missing":
        return "the finalized captain round for this tournament is missing"
    if reason == "ready_round_missing":
        return "the source ready-check round for this tournament is missing"
    return reason.replace("_", " ")

def deadlock_auto_assignment_stale_detail(stale_reasons: tuple[str, ...]) -> str:
    details = ", ".join(deadlock_auto_assignment_stale_reason_text(reason) for reason in stale_reasons)
    return f"This auto-assignment run is stale: {details}. Generate a fresh run first."

def deadlock_auto_assignment_input_fingerprint_from_run(
    run_row: TournamentDeadlockAssignmentRun,
) -> dict[str, Any] | None:
    snapshot = dict(run_row.result_snapshot or {})
    fingerprint = snapshot.get("input_fingerprint")
    if not isinstance(fingerprint, dict):
        return None
    return fingerprint

async def build_deadlock_auto_assignment_inputs(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    captain_round: TournamentDeadlockCaptainRound,
) -> DeadlockAutoAssignmentInputs:
    """Read freshness inputs without changing captain entries or team count."""
    assigned = await _assigned_captain_teams(db_session, captain_round=captain_round)
    manual_fixture = await db_session.scalar(
        select(Tournament.admin_test_fixture).where(Tournament.id == tournament_id)
    )
    players = None if manual_fixture else await _regular_assignment_players(
        db_session, tournament_id, captain_round.source_ready_round_id
    )
    return await _assignment_inputs_from_players(
        db_session, captain_round=captain_round, assigned=assigned, players=players
    )


async def _assignment_inputs_from_players(
    db_session: AsyncSession,
    *,
    captain_round: TournamentDeadlockCaptainRound,
    assigned: dict[str, str],
    players: list[dict[str, Any]] | None,
) -> DeadlockAutoAssignmentInputs:
    captains: list[dict[str, Any]] = []
    ready_players: list[dict[str, Any]] = []
    frozen = bool(players and "dream_slots" in players[0])
    slot_rows: list[dict[str, Any]] = []
    if players is None:
        # Manual fixtures include all active humans and only enough prepared
        # synthetic players to fill the chosen team count.
        captains = await _fixture_captain_rows(
            db_session, tournament_id=captain_round.tournament_id, team_ids_by_user_id=assigned
        )
        ready_players = await deadlock_ready_player_rows_for_assignment(
            db_session,
            tournament_id=captain_round.tournament_id,
            source_ready_round_id=captain_round.source_ready_round_id,
            exclude_user_ids=[str(row["user_id"]) for row in captains],
        )
    else:
        for player in players:
            member = {
                key: player[key]
                for key in ("user_id", "username", "rank", "subrank", "playtime", "pool", "roles")
            }
            user_id = player["user_id"]
            team_id = assigned.get(user_id)
            if team_id is None:
                ready_players.append(member)
                continue
            captains.append({**member, "team_name": player["captain_team_name"], "team_id": team_id})
            if frozen:
                slot_rows.extend({"user_id": user_id, **slot} for slot in player["dream_slots"])

    if not frozen and captains:
        # Legacy rounds and manual fixtures still use current profile slots.
        # Read columns explicitly so pre-lock ORM objects cannot mask changes.
        profile_slots = await db_session.execute(
            select(
                DeadlockDreamSlot.user_id,
                DeadlockDreamSlot.slot_number,
                DeadlockDreamSlot.allowed_roles,
                DeadlockDreamSlot.desired_heroes,
            ).where(DeadlockDreamSlot.user_id.in_([row["user_id"] for row in captains]))
        )
        slot_rows = [dict(row._mapping) for row in profile_slots]
    dream_slots = tuple(build_captain_team_dream_slot_rows(captains, slot_rows))
    return DeadlockAutoAssignmentInputs(
        captain_round=captain_round,
        captain_rows=tuple(captains),
        ready_player_rows=tuple(ready_players),
        dream_slot_rows=dream_slots,
        input_fingerprint=build_auto_assignment_input_fingerprint(
            captains, ready_players, dream_slots, include_team_names=not frozen
        ),
    )


async def reconcile_deadlock_auto_assignment_inputs(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    captain_round: TournamentDeadlockCaptainRound,
    now: datetime,
) -> tuple[tuple[str, ...], DeadlockAutoAssignmentInputs]:
    """Share one eligibility read between captain reranking and assignment.

    First lock always calls this again *after* waiting for the user locks.
    Generation-time availability cannot authorize a roster commitment.
    """
    if tournament.admin_test_fixture:
        players = None
        candidates = await deadlock_ready_candidate_rows_for_round(
            db_session, tournament_id=tournament.id, round_id=captain_round.source_ready_round_id
        )
    else:
        players = await _regular_assignment_players(
            db_session, tournament.id, captain_round.source_ready_round_id
        )
        candidates = players
    unavailable, assigned = await _reconcile_captain_entries(
        db_session,
        captain_round=captain_round,
        candidate_rows=candidates,
        now=now,
        manual_fixture=tournament.admin_test_fixture,
    )
    inputs = await _assignment_inputs_from_players(
        db_session, captain_round=captain_round, assigned=assigned, players=players
    )
    return unavailable, inputs


async def deadlock_latest_auto_assignment_inputs_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> DeadlockAutoAssignmentInputs | None:
    captain_round = await deadlock_finalized_captain_round_for_tournament(
        db_session,
        tournament_id=tournament_id,
    )
    if captain_round is None:
        return None
    return await build_deadlock_auto_assignment_inputs(
        db_session,
        tournament_id=tournament_id,
        captain_round=captain_round,
    )

async def deadlock_auto_assignment_run_freshness(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    run_row: TournamentDeadlockAssignmentRun,
    current_inputs: DeadlockAutoAssignmentInputs | None = None,
) -> AutoAssignmentRunFreshness:
    inputs = current_inputs or await deadlock_latest_auto_assignment_inputs_for_tournament(
        db_session,
        tournament_id=tournament_id,
    )
    return evaluate_auto_assignment_run_freshness(
        run_source_captain_round_id=run_row.source_captain_round_id,
        current_source_captain_round_id=inputs.captain_round.id if inputs is not None else None,
        run_source_ready_round_id=run_row.source_ready_round_id,
        current_source_ready_round_id=inputs.captain_round.source_ready_round_id if inputs is not None else None,
        stored_input_fingerprint=deadlock_auto_assignment_input_fingerprint_from_run(run_row),
        current_input_fingerprint=inputs.input_fingerprint if inputs is not None else None,
    )

async def generate_deadlock_auto_assignment_run_for_tournament(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    actor_user_id: str | None,
) -> TournamentDeadlockAssignmentRun:
    # This service is also called by the worker, which does not share the API
    # route dependency locks. Refresh the authoritative parent under the
    # workflow lock before inspecting roster state or committing a new run.
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock auto-assignment",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    published_run = await deadlock_published_auto_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    if published_run is not None and published_run.status == "locked":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The current published roster is locked. Unlocking is not supported; generate changes in a new tournament state instead.",
        )

    active_captain_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_captain_round is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Finalize or close the active captain round before running auto-assignment.",
        )

    captain_round = await deadlock_finalized_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    if captain_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Finalize a captain round before running auto-assignment.",
        )

    try:
        _, current_inputs = await reconcile_deadlock_auto_assignment_inputs(
            db_session,
            tournament=tournament,
            captain_round=captain_round,
            now=datetime.now(UTC),
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    latest_run = await deadlock_auto_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    if latest_run is not None:
        latest_run_freshness = await deadlock_auto_assignment_run_freshness(
            db_session,
            tournament_id=tournament.id,
            run_row=latest_run,
            current_inputs=current_inputs,
        )
        if not latest_run_freshness.is_stale:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "The latest auto-assignment run already matches the current captain, player, "
                    "and dream-slot inputs. Publish or lock it instead of rerunning."
                ),
            )

    captain_rows = list(current_inputs.captain_rows)
    if len(captain_rows) != captain_round.teams_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The finalized captain round does not have the required assigned captains. "
                f"expected={captain_round.teams_count} actual={len(captain_rows)}"
            ),
        )

    engine = AutoAssignmentEngine()
    try:
        with measure_compute_block():
            run = engine.solve(
                captain_rows,
                list(current_inputs.ready_player_rows),
                list(current_inputs.dream_slot_rows),
            )
    except AutoAssignmentError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    result_snapshot = dict(run.result_snapshot)
    result_snapshot["input_fingerprint"] = current_inputs.input_fingerprint

    run_row = TournamentDeadlockAssignmentRun(
        tournament_id=tournament.id,
        source_captain_round_id=captain_round.id,
        source_ready_round_id=captain_round.source_ready_round_id,
        created_by_user_id=actor_user_id,
        status="generated",
        summary_text=run.summary_text,
        result_snapshot=result_snapshot,
        candidate_pool_user_ids=[str(player.user_id) for player in run.candidate_pool],
        leftover_user_ids=[str(player.user_id) for player in run.leftovers],
    )
    db_session.add(run_row)
    await db_session.flush()

    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="tournament.deadlock.auto_assignment.run",
        subject_type="tournament_deadlock_assignment_run",
        subject_id=run_row.id,
        payload={
            "tournament_slug": tournament.slug,
            "source_captain_round_id": captain_round.id,
            "source_ready_round_id": captain_round.source_ready_round_id,
            "candidate_pool_size": len(run.candidate_pool),
            "leftover_count": len(run.leftovers),
            "spread_percent": round(run.optimization_summary.spread, 4),
            "mad_percent": round(run.optimization_summary.mad_percent, 4),
        },
    )
    await db_session.commit()
    await db_session.refresh(run_row)
    return run_row


async def _ensure_deadlock_bracket_graph(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    run_row: TournamentDeadlockAssignmentRun,
    actor_user_id: str | None,
    materialized_teams: tuple[TournamentTeam, ...] | None = None,
) -> bool:
    """Seed the complete bracket once, inside the roster-lock transaction."""

    existing_match_count = int(
        await db_session.scalar(
            select(func.count())
            .select_from(TournamentMatch)
            .where(TournamentMatch.tournament_id == tournament.id)
        )
        or 0
    )
    previous_revision = int(tournament.bracket_revision or 0)
    try:
        created_matches, opening_matches = await create_full_bracket_graph(
            db_session,
            tournament=tournament,
            locked_run=run_row,
            materialized_teams=materialized_teams,
        )
    except IntegrityError as exc:
        raise TournamentWorkflowError(
            "The bracket graph could not be seeded because a match constraint failed."
        ) from exc
    if existing_match_count:
        return False

    if not created_matches:
        raise TournamentWorkflowError("The bracket graph was not created for the locked roster.")

    # ``create_full_bracket_graph`` advances the revision only when it creates
    # the graph. Keep the assertion close to the handoff so a future caller
    # cannot accidentally turn an idempotent repair into a second revision.
    if int(tournament.bracket_revision or 0) != previous_revision + 1:
        raise TournamentWorkflowError(
            "The bracket graph did not advance the tournament revision exactly once."
        )
    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="match.seed_opening_round.deadlock_lock",
        subject_type="tournament",
        subject_id=tournament.id,
        payload={
            "tournament_slug": tournament.slug,
            "source_run_id": run_row.id,
            "match_count": len(created_matches),
            "opening_match_count": len(opening_matches),
            "revision": tournament.bracket_revision,
            "matches": [
                {
                    "round_number": match.round_number,
                    "sequence_number": match.sequence_number,
                    "home_label": match.home_label,
                    "away_label": match.away_label,
                    "title": match.title,
                }
                for match in created_matches
            ],
        },
    )
    return True


async def finalize_deadlock_assignment_with_commitments(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    run_row: TournamentDeadlockAssignmentRun,
    actor_user_id: str | None,
    now: datetime,
) -> tuple[bool, tuple[str, ...]]:
    # Worker and direct callers may hold stale objects. Reacquire and refresh
    # both parent rows before making any lifecycle or availability decision.
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    locked_run = await lock_deadlock_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
        run_id=run_row.id,
    )
    if locked_run is None:
        raise TournamentWorkflowError("The assignment run no longer exists.")
    return await finalize_locked_deadlock_assignment_with_commitments(
        db_session,
        tournament=tournament,
        run_row=locked_run,
        actor_user_id=actor_user_id,
        now=now,
    )


async def finalize_locked_deadlock_assignment_with_commitments(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    run_row: TournamentDeadlockAssignmentRun,
    actor_user_id: str | None,
    now: datetime,
) -> tuple[bool, tuple[str, ...]]:
    """Finish a handoff after locking and refreshing the tournament, then its run.

    The route holds both FOR UPDATE locks through commit. Direct and worker
    callers acquire them via finalize_deadlock_assignment_with_commitments.
    First lock continues with the source captain round, ready users in ID
    order, captain entries, current teams and slots, then bracket matches.
    """
    if run_row.tournament_id != tournament.id:
        raise TournamentWorkflowError("The assignment run does not belong to the tournament.")
    if run_row.status == "locked":
        # A played bracket can have intentionally released commitments. Under
        # the tournament lock the graph cannot disappear between this probe
        # and validation. Validate its size before touching any roster rows.
        if await db_session.scalar(select(exists().where(TournamentMatch.tournament_id == tournament.id))):
            await create_full_bracket_graph(db_session, tournament=tournament, locked_run=run_row)
            return False, ()
        if tournament.bracket_revision:
            raise TournamentWorkflowError(
                "The bracket revision is already advanced but its graph is missing."
            )
        if tournament.status in {"completed", "cancelled"}:
            raise TournamentWorkflowError("A terminal tournament cannot repair a missing bracket.")

        # Only a pre-handoff, nonterminal legacy run can need this repair.
        existing_team_count = int(
            await db_session.scalar(
                select(func.count())
                .select_from(TournamentTeam)
                .where(TournamentTeam.tournament_id == tournament.id)
            )
            or 0
        )
        if existing_team_count == 0:
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=run_row,
                now=now,
            )
        else:
            # Recovery reads the already-normalized roster without replacing
            # it. Keep the same team-row lock boundary as materialization so
            # the member snapshot cannot change between commitments and graph
            # repair, even for an older run that predates this handoff path.
            locked_team_ids = await db_session.scalars(
                select(TournamentTeam.id)
                .where(TournamentTeam.tournament_id == tournament.id)
                .order_by(TournamentTeam.id.asc())
                .with_for_update()
            )
            locked_team_ids.all()

        legacy_roster_user_ids = tuple(
            str(user_id)
            for user_id in (
                await db_session.scalars(
                    select(TournamentTeamMember.user_id)
                    .where(TournamentTeamMember.tournament_id == tournament.id)
                    .order_by(TournamentTeamMember.user_id.asc())
                )
            ).all()
        )
        locked_user_ids = await lock_commitment_users(
            db_session,
            legacy_roster_user_ids,
        )
        if len(locked_user_ids) != len(legacy_roster_user_ids):
            raise TournamentWorkflowError("One or more locked roster players no longer exist.")

        try:
            # The commitment writer is itself idempotent: it keeps matching
            # active rows and fills only missing members in a partially
            # repaired legacy roster.
            await create_assignment_commitments(
                db_session,
                run_row=run_row,
                activated_at=now,
            )
        except (PlayerCommitmentConflict, IntegrityError) as exc:
            if isinstance(exc, IntegrityError) and not is_commitment_conflict(exc):
                raise
            raise TournamentWorkflowError("The roster has an overlapping team commitment.") from exc

        await _ensure_deadlock_bracket_graph(
            db_session,
            tournament=tournament,
            run_row=run_row,
            actor_user_id=actor_user_id,
        )
        return False, ()
    if run_row.status != "published":
        raise TournamentWorkflowError("Publish the roster before locking it.")
    ensure_deadlock_roster_staging_allowed(
        format_slug=tournament.format_slug,
        tournament_status=tournament.status,
        has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
            db_session,
            tournament=tournament,
        ),
        action_name="Deadlock roster locking",
    )

    captain_round = await db_session.scalar(
        select(TournamentDeadlockCaptainRound)
        .where(
            TournamentDeadlockCaptainRound.id == run_row.source_captain_round_id,
            TournamentDeadlockCaptainRound.tournament_id == tournament.id,
            TournamentDeadlockCaptainRound.source_ready_round_id == run_row.source_ready_round_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if captain_round is None or captain_round.status != "finalized":
        raise TournamentWorkflowError("The finalized captain round for this roster is missing.")

    with ready_profile_read_scope(db_session):
        await _lock_assignment_candidates(
            db_session, tournament=tournament, round_id=captain_round.source_ready_round_id
        )
        unavailable_user_ids, current_inputs = await reconcile_deadlock_auto_assignment_inputs(
            db_session,
            tournament=tournament,
            captain_round=captain_round,
            now=now,
        )
    captain_rows = list(current_inputs.captain_rows)
    if len(captain_rows) != captain_round.teams_count:
        raise TournamentWorkflowError(
            "The available player pool cannot provide every required captain. "
            f"expected={captain_round.teams_count} actual={len(captain_rows)}"
        )

    freshness = await deadlock_auto_assignment_run_freshness(
        db_session,
        tournament_id=tournament.id,
        run_row=run_row,
        current_inputs=current_inputs,
    )
    fingerprint = deadlock_auto_assignment_input_fingerprint_from_run(run_row)
    # Legacy runs have no fingerprint. Re-solve when a candidate was lost
    # or the effective team count changed, and always rematerialize them.
    rebalanced = freshness.is_stale or (
        fingerprint is None
        and (
            bool(unavailable_user_ids)
            or len((run_row.result_snapshot or {}).get("teams") or []) != captain_round.teams_count
        )
    )
    reuse_published = (
        not rebalanced
        and run_row.published_at is not None
        and run_row.locked_at is None
        and fingerprint == current_inputs.input_fingerprint
    )
    if rebalanced:
        with measure_compute_block():
            assignment = AutoAssignmentEngine().solve(
                captain_rows,
                list(current_inputs.ready_player_rows),
                list(current_inputs.dream_slot_rows),
            )
        result_snapshot = dict(assignment.result_snapshot)
        result_snapshot["input_fingerprint"] = current_inputs.input_fingerprint
        run_row.summary_text = assignment.summary_text
        run_row.result_snapshot = result_snapshot
        run_row.candidate_pool_user_ids = [
            str(player.user_id) for player in assignment.candidate_pool
        ]
        run_row.leftover_user_ids = [str(player.user_id) for player in assignment.leftovers]
        await db_session.flush()

    teams, members = await materialize_assignment_run_teams(
        db_session,
        tournament=tournament,
        run_row=run_row,
        now=now,
        reuse_published=reuse_published,
    )
    # The normalized table enforces one user per tournament and one occupant
    # per slot 0..6. Check completeness and eligibility before activation,
    # including for older runs whose original inputs cannot be compared.
    eligible = {row["user_id"] for row in current_inputs.ready_player_rows}
    eligible.update(row["user_id"] for row in captain_rows)
    if (
        len(teams) != captain_round.teams_count
        or len(members) != len(teams) * DEADLOCK_PLAYERS_PER_TEAM
        or any(member.user_id not in eligible for member in members)
    ):
        raise TournamentWorkflowError("The roster requires complete seven-player teams of available players.")

    try:
        committed_players = await activate_materialized_assignment(
            db_session,
            run_row=run_row,
            activated_at=now,
            member_count=len(members),
        )
    except (PlayerCommitmentConflict, IntegrityError) as exc:
        if isinstance(exc, IntegrityError) and not is_commitment_conflict(exc):
            raise
        raise TournamentWorkflowError(
            "Player availability changed during roster locking. Retry the lock to rebalance."
        ) from exc

    run_row.status = transition_auto_assignment_run_status(run_row.status, "locked")
    run_row.published_at = run_row.published_at or now
    run_row.published_by_user_id = run_row.published_by_user_id or actor_user_id
    run_row.locked_at = now
    run_row.locked_by_user_id = actor_user_id
    await _ensure_deadlock_bracket_graph(
        db_session,
        tournament=tournament,
        run_row=run_row,
        actor_user_id=actor_user_id,
        materialized_teams=teams,
    )
    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="tournament.deadlock.auto_assignment.commitments.activate",
        subject_type="tournament_deadlock_assignment_run",
        subject_id=run_row.id,
        payload={
            "tournament_slug": tournament.slug,
            "rebalanced": rebalanced,
            "unavailable_user_ids": list(unavailable_user_ids),
            "committed_players": committed_players,
        },
    )
    return rebalanced, unavailable_user_ids
