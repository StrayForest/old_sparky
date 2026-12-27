from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import bindparam, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.services.player_commitments import release_active_commitments
from apps.platform_api.app.services.tournament_participant_capacity import (
    release_participant_slot,
)
from apps.platform_api.app.services.tournament_workflow import (
    prune_participant_from_active_captain_round,
    prune_participant_from_active_ready_round,
)
from python_packages.platform_infra.audit import write_audit_log
from python_packages.platform_infra.models import (
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentMatch,
    TournamentParticipant,
    User,
)


INACTIVE_PARTICIPANT_STATUSES = frozenset({"withdrawn", "disqualified"})
TERMINAL_TOURNAMENT_STATUSES = frozenset({"completed", "cancelled"})
GLOBAL_BAN_MODERATION_NOTE = "Global tournament participation ban."


class TournamentParticipationBanned(ValueError):
    """Raised when a user with a global tournament ban attempts to participate."""


class TournamentBanImpactChanged(ValueError):
    """Raised when a confirmed ban preview no longer matches durable state."""


class TournamentBanConfirmationRequired(ValueError):
    """Raised when an operator has not explicitly confirmed the current preview."""


class TournamentBanAlreadyActive(ValueError):
    """Raised when a second ban is attempted without first clearing the current ban."""


class TournamentBanNotActive(ValueError):
    """Raised when an operator tries to clear a ban that is already absent."""


@dataclass(frozen=True, slots=True)
class TournamentBanParticipation:
    participant_id: str
    tournament_id: str
    slug: str
    name: str
    tournament_status: str
    participant_status: str
    effect: str
    reason: str | None
    resolution: str | None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "participant_id": self.participant_id,
            "tournament_id": self.tournament_id,
            "slug": self.slug,
            "name": self.name,
            "tournament_status": self.tournament_status,
            "participant_status": self.participant_status,
            "effect": self.effect,
            "reason": self.reason,
            "resolution": self.resolution,
        }


@dataclass(frozen=True, slots=True)
class TournamentBanPreview:
    user_id: str
    active: bool
    reason: str | None
    created_at: datetime | None
    actor_user_id: str | None
    preview_token: str
    participations: tuple[TournamentBanParticipation, ...]

    @property
    def planned_participations(self) -> tuple[TournamentBanParticipation, ...]:
        return tuple(item for item in self.participations if item.effect == "disqualify")

    @property
    def remaining_participations(self) -> tuple[TournamentBanParticipation, ...]:
        return tuple(item for item in self.participations if item.effect == "retain")


@dataclass(frozen=True, slots=True)
class TournamentBanMutation:
    user: User
    preview: TournamentBanPreview
    changed: bool
    affected_participations: int = 0
    changed_tournament_ids: tuple[str, ...] = ()
    changed_tournament_slugs: tuple[str, ...] = ()


def user_is_tournament_banned(user: User) -> bool:
    return user.tournament_banned_at is not None


def ensure_user_can_participate(user: User | None) -> User:
    if user is None:
        raise TournamentParticipationBanned(
            "This account is not available for tournament participation."
        )
    if user_is_tournament_banned(user):
        raise TournamentParticipationBanned(
            "This account is not eligible to participate in tournaments."
        )
    return user


PARTICIPATION_USER_LOCK = (
    select(User)
    .where(User.id == bindparam("participation_user_id"))
    .with_for_update()
    .execution_options(populate_existing=True)
)


async def lock_user_for_participation(
    db_session: AsyncSession,
    *,
    user_id: str,
) -> User:
    user = await db_session.scalar(
        PARTICIPATION_USER_LOCK, {"participation_user_id": user_id}
    )
    return ensure_user_can_participate(user)


async def tournament_ban_preview(
    db_session: AsyncSession,
    *,
    user: User,
) -> TournamentBanPreview:
    has_locked_run = exists(
        select(1).where(
            TournamentDeadlockAssignmentRun.tournament_id == Tournament.id,
            TournamentDeadlockAssignmentRun.status == "locked",
        )
    )
    has_matches = exists(
        select(1).where(TournamentMatch.tournament_id == Tournament.id)
    )
    rows = (
        await db_session.execute(
            select(
                TournamentParticipant,
                Tournament,
                has_locked_run.label("has_locked_run"),
                has_matches.label("has_matches"),
            )
            .join(Tournament, Tournament.id == TournamentParticipant.tournament_id)
            .where(
                TournamentParticipant.user_id == user.id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
                Tournament.status.not_in(TERMINAL_TOURNAMENT_STATUSES),
            )
            .order_by(Tournament.id.asc(), TournamentParticipant.id.asc())
            .execution_options(populate_existing=True)
        )
    ).all()

    participations: list[TournamentBanParticipation] = []
    token_rows: list[dict[str, object]] = []
    for participant, tournament, has_locked_run_value, has_matches_value in rows:
        locked = bool(has_locked_run_value)
        matches = bool(has_matches_value)
        if locked or matches:
            reason = (
                "locked_roster_and_matches"
                if locked and matches
                else "locked_roster"
                if locked
                else "matches_exist"
            )
            item = TournamentBanParticipation(
                participant_id=str(participant.id),
                tournament_id=str(tournament.id),
                slug=str(tournament.slug),
                name=str(tournament.name),
                tournament_status=str(tournament.status),
                participant_status=str(participant.status),
                effect="retain",
                reason=reason,
                resolution=(
                    "Existing locked roster and match history remain unchanged; "
                    "an admin can disqualify this participant from the tournament panel without "
                    "rewriting the bracket, or the current tournament can finish."
                ),
            )
        else:
            item = TournamentBanParticipation(
                participant_id=str(participant.id),
                tournament_id=str(tournament.id),
                slug=str(tournament.slug),
                name=str(tournament.name),
                tournament_status=str(tournament.status),
                participant_status=str(participant.status),
                effect="disqualify",
                reason="unlocked_without_matches",
                resolution="The participant row is retained with disqualified status.",
            )
        participations.append(item)
        token_rows.append(
            {
                "participant_id": item.participant_id,
                "tournament_id": item.tournament_id,
                "slug": item.slug,
                "name": item.name,
                "participant_status": item.participant_status,
                "tournament_status": item.tournament_status,
                "has_locked_run": locked,
                "has_matches": matches,
                "effect": item.effect,
            }
        )

    token_payload = {
        "user_id": str(user.id),
        "ban_created_at": (
            user.tournament_banned_at.astimezone(UTC).isoformat()
            if user.tournament_banned_at is not None
            else None
        ),
        "ban_reason": user.tournament_ban_reason,
        "ban_actor_user_id": user.tournament_banned_by_user_id,
        "participations": token_rows,
    }
    preview_token = hashlib.sha256(
        json.dumps(token_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return TournamentBanPreview(
        user_id=str(user.id),
        active=user_is_tournament_banned(user),
        reason=user.tournament_ban_reason,
        created_at=user.tournament_banned_at,
        actor_user_id=user.tournament_banned_by_user_id,
        preview_token=preview_token,
        participations=tuple(participations),
    )


async def _lock_preview_tournaments(
    db_session: AsyncSession,
    *,
    preview: TournamentBanPreview,
) -> dict[str, Tournament]:
    tournament_ids = sorted({item.tournament_id for item in preview.participations})
    if not tournament_ids:
        return {}
    locked_tournaments = list(
        (
            await db_session.scalars(
                select(Tournament)
                .where(Tournament.id.in_(tournament_ids))
                .order_by(Tournament.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .all()
    )
    locked_by_id = {str(tournament.id): tournament for tournament in locked_tournaments}
    locked_ids = set(locked_by_id)
    if locked_ids != set(tournament_ids):
        await db_session.rollback()
        raise TournamentBanImpactChanged(
            "Tournament participation changed after preview. Refresh and review the current impact."
        )
    return locked_by_id


async def apply_tournament_ban(
    db_session: AsyncSession,
    *,
    user_id: str,
    actor_user_id: str,
    reason: str,
    expected_preview_token: str,
    confirmed: bool,
    now: datetime,
) -> TournamentBanMutation:
    if not confirmed:
        raise TournamentBanConfirmationRequired(
            "Review the tournament participation preview and confirm the ban operation."
        )
    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise ValueError("A reason is required to set a tournament participation ban.")

    target_user = await db_session.scalar(
        select(User)
        .where(User.id == user_id)
        .execution_options(populate_existing=True)
    )
    if target_user is None:
        raise LookupError("User not found.")
    initial_preview = await tournament_ban_preview(db_session, user=target_user)
    if initial_preview.preview_token != expected_preview_token:
        await db_session.rollback()
        raise TournamentBanImpactChanged(
            "Tournament participation changed after preview. Refresh and review the current impact."
        )
    locked_tournaments = await _lock_preview_tournaments(
        db_session,
        preview=initial_preview,
    )

    target_user = await db_session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target_user is None:
        await db_session.rollback()
        raise LookupError("User not found.")

    current_preview = await tournament_ban_preview(db_session, user=target_user)
    if current_preview.preview_token != expected_preview_token:
        await db_session.rollback()
        raise TournamentBanImpactChanged(
            "Tournament participation changed after preview. Refresh and review the current impact."
        )
    if current_preview.active:
        await db_session.rollback()
        raise TournamentBanAlreadyActive("This user already has a tournament participation ban.")

    now_utc = now.astimezone(UTC)
    target_user.tournament_ban_reason = cleaned_reason
    target_user.tournament_banned_at = now_utc
    target_user.tournament_banned_by_user_id = actor_user_id

    changed_participations = 0
    changed_tournaments: dict[str, str] = {}
    for item in current_preview.planned_participations:
        participant = await db_session.scalar(
            select(TournamentParticipant)
            .where(
                TournamentParticipant.id == item.participant_id,
                TournamentParticipant.tournament_id == item.tournament_id,
                TournamentParticipant.user_id == user_id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if participant is None:
            await db_session.rollback()
            raise TournamentBanImpactChanged(
                "Tournament participation changed after preview. "
                "Refresh and review the current impact."
            )

        previous_status = participant.status
        participant.status = "disqualified"
        participant.moderation_note = GLOBAL_BAN_MODERATION_NOTE
        participant.moderated_at = now_utc
        participant.moderated_by_user_id = actor_user_id
        await release_participant_slot(db_session, participant_id=participant.id)
        tournament = locked_tournaments.get(item.tournament_id)
        if tournament is None:
            await db_session.rollback()
            raise TournamentBanImpactChanged(
                "Tournament participation changed after preview. "
                "Refresh and review the current impact."
            )
        await prune_participant_from_active_ready_round(
            db_session,
            tournament=tournament,
            user_id=user_id,
            actor_user_id=actor_user_id,
            now=now_utc,
            participant_status="disqualified",
        )
        await prune_participant_from_active_captain_round(
            db_session,
            tournament=tournament,
            user_id=user_id,
            actor_user_id=actor_user_id,
            now=now_utc,
            participant_status="disqualified",
        )
        await release_active_commitments(
            db_session,
            tournament_id=item.tournament_id,
            user_ids=[user_id],
            released_at=now_utc,
            release_reason="global_tournament_ban",
        )
        tournament.updated_at = _monotonic_timestamp(tournament.updated_at, now_utc)
        changed_participations += 1
        changed_tournaments[item.tournament_id] = tournament.slug
        await write_audit_log(
            db_session,
            actor_user_id=actor_user_id,
            action="tournament.participant.global_ban",
            subject_type="tournament_participant",
            subject_id=participant.id,
            payload={
                "tournament_slug": tournament.slug,
                "user_id": user_id,
                "from_status": previous_status,
                "to_status": "disqualified",
            },
        )

    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="admin.user.tournament_ban",
        subject_type="user",
        subject_id=user_id,
        payload={
            "reason": cleaned_reason,
            "affected_participations": changed_participations,
            "remaining_participations": len(current_preview.remaining_participations),
            "affected_tournament_ids": sorted(changed_tournaments),
            "remaining_tournament_ids": sorted(
                {item.tournament_id for item in current_preview.remaining_participations}
            ),
        },
    )
    next_preview = await tournament_ban_preview(db_session, user=target_user)
    return TournamentBanMutation(
        user=target_user,
        preview=next_preview,
        changed=True,
        affected_participations=changed_participations,
        changed_tournament_ids=tuple(sorted(changed_tournaments)),
        changed_tournament_slugs=tuple(
            changed_tournaments[tournament_id]
            for tournament_id in sorted(changed_tournaments)
        ),
    )


async def clear_tournament_ban(
    db_session: AsyncSession,
    *,
    user_id: str,
    actor_user_id: str,
    reason: str,
    expected_preview_token: str,
    confirmed: bool,
    now: datetime,
) -> TournamentBanMutation:
    if not confirmed:
        raise TournamentBanConfirmationRequired(
            "Review the tournament participation preview and confirm the ban removal."
        )
    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise ValueError("A reason is required to clear a tournament participation ban.")

    target_user = await db_session.scalar(
        select(User)
        .where(User.id == user_id)
        .execution_options(populate_existing=True)
    )
    if target_user is None:
        raise LookupError("User not found.")
    initial_preview = await tournament_ban_preview(db_session, user=target_user)
    if initial_preview.preview_token != expected_preview_token:
        await db_session.rollback()
        raise TournamentBanImpactChanged(
            "Tournament participation changed after preview. Refresh and review the current impact."
        )
    await _lock_preview_tournaments(db_session, preview=initial_preview)

    target_user = await db_session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target_user is None:
        await db_session.rollback()
        raise LookupError("User not found.")
    current_preview = await tournament_ban_preview(db_session, user=target_user)
    if current_preview.preview_token != expected_preview_token:
        await db_session.rollback()
        raise TournamentBanImpactChanged(
            "Tournament participation changed after preview. Refresh and review the current impact."
        )
    if not current_preview.active:
        await db_session.rollback()
        raise TournamentBanNotActive(
            "This user does not have an active tournament participation ban."
        )

    now_utc = now.astimezone(UTC)
    target_user.tournament_ban_reason = None
    target_user.tournament_banned_at = None
    target_user.tournament_banned_by_user_id = None
    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action="admin.user.tournament_unban",
        subject_type="user",
        subject_id=user_id,
        payload={
            "reason": cleaned_reason,
            "cleared_at": now_utc.isoformat(),
            "remaining_participations": len(current_preview.participations),
            "remaining_tournament_ids": sorted(
                {item.tournament_id for item in current_preview.participations}
            ),
            "previous_ban_created_at": (
                current_preview.created_at.isoformat()
                if current_preview.created_at is not None
                else None
            ),
        },
    )
    next_preview = await tournament_ban_preview(db_session, user=target_user)
    return TournamentBanMutation(
        user=target_user,
        preview=next_preview,
        changed=True,
    )


def _monotonic_timestamp(current: datetime | None, candidate: datetime) -> datetime:
    if current is None:
        return candidate
    normalized_current = current.astimezone(UTC)
    if candidate <= normalized_current:
        return normalized_current + timedelta(milliseconds=1)
    return candidate
