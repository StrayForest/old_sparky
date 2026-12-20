from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.api.pagination import (
    PARTICIPANT_LIST_DEFAULT_LIMIT,
    PARTICIPANT_LIST_MAX_LIMIT,
)
from apps.platform_api.app.api.participation_schemas import (
    AdminTournamentBanCapabilities,
    AdminTournamentBanMutationRequest,
    AdminTournamentBanParticipationReference,
    AdminTournamentBanResponse,
    AdminTournamentParticipantAddRequest,
    AdminTournamentParticipantCapabilities,
    AdminTournamentParticipantModerationRequest,
    AdminTournamentParticipantRemoveRequest,
    AdminTournamentParticipantResponse,
    AdminTournamentParticipationBanSummary,
    AdminTournamentParticipantsCapabilities,
    AdminTournamentParticipantsListResponse,
)
from apps.platform_api.app.api.routes.tournaments import (
    _refresh_tournament_profile_access_after_commit,
    create_participant,
    ensure_no_existing_participant,
    ensure_participant_join_limits,
    get_participant_or_404,
    get_tournament_or_404,
    normalized_team_name,
    refresh_tournament_list_read_model_after_commit,
)
from apps.platform_api.app.services.tournament_participation_ban import (
    TournamentBanAlreadyActive,
    TournamentBanConfirmationRequired,
    TournamentBanImpactChanged,
    TournamentBanNotActive,
    TournamentParticipationBanned,
    apply_tournament_ban,
    clear_tournament_ban,
    ensure_user_can_participate,
    tournament_ban_preview,
    user_is_tournament_banned,
)
from apps.platform_api.app.services.player_commitments import release_active_commitments
from apps.platform_api.app.services.tournament_participant_capacity import (
    claim_slot_for_existing_participant,
    release_participant_slot,
)
from apps.platform_api.app.services.tournament_runtime_cache import (
    invalidate_tournament_runtime_caches,
)
from apps.platform_api.app.services.tournament_workflow import (
    is_solo_tournament_format,
    participant_status_is_inactive,
    lock_tournament_for_workflow,
    prune_participant_from_active_captain_round,
    prune_participant_from_active_ready_round,
    tournament_has_locked_deadlock_roster,
)
from python_packages.platform_domain.tournaments import (
    TournamentWorkflowError,
    can_organizer_manage_participants,
    ensure_participant_restoration_allowed,
    ensure_deadlock_registration_changes_allowed,
    ensure_organizer_can_moderate_participants,
    next_participant_statuses,
    transition_participant_status,
)
from python_packages.platform_infra.audit import write_audit_log
from python_packages.platform_infra.db import get_db_session
from python_packages.platform_infra.models import (
    PlayerProfile,
    Tournament,
    TournamentMatch,
    TournamentParticipant,
    User,
)
from python_packages.platform_infra.security import get_authenticated_session


router = APIRouter()


def _ensure_admin(auth_session) -> None:
    if not (set(auth_session.role_slugs) & {"admin", "superadmin"}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role is required.",
        )


async def _has_matches(db_session: AsyncSession, *, tournament_id: str) -> bool:
    match_id = await db_session.scalar(
        select(TournamentMatch.id)
        .where(TournamentMatch.tournament_id == tournament_id)
        .limit(1)
    )
    return match_id is not None


async def _participant_capability_state(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    participant: TournamentParticipant,
    user: User,
) -> tuple[list[str], AdminTournamentParticipantCapabilities]:
    if tournament.status in {"completed", "cancelled"}:
        return [], AdminTournamentParticipantCapabilities(
            can_remove=False,
            can_change_status=False,
            blocked_reason="Completed and cancelled tournaments are read-only.",
            blocked_reason_code="tournament_terminal",
        )

    available_statuses = list(next_participant_statuses(participant.status))
    is_banned = user_is_tournament_banned(user)
    if is_banned:
        available_statuses = [
            value
            for value in available_statuses
            if participant_status_is_inactive(value)
        ]
    restoration_blocked_reason = None
    restoration_blocked_code = None
    if participant_status_is_inactive(participant.status) and not user_is_tournament_banned(user):
        has_matches = await _has_matches(db_session, tournament_id=tournament.id)
        has_locked_roster = await tournament_has_locked_deadlock_roster(
            db_session,
            tournament=tournament,
        )
        try:
            ensure_participant_restoration_allowed(
                tournament_status=tournament.status,
                has_locked_deadlock_roster=has_locked_roster,
                has_matches=has_matches,
            )
        except TournamentWorkflowError as exc:
            available_statuses = [
                value for value in available_statuses if participant_status_is_inactive(value)
            ]
            if has_matches:
                restoration_blocked_code = "matches_exist"
            elif has_locked_roster:
                restoration_blocked_code = "locked_roster"
            else:
                restoration_blocked_code = "registration_closed"
            restoration_blocked_reason = str(exc)

    can_remove = not participant_status_is_inactive(participant.status)
    can_change_status = bool(available_statuses)
    blocked_reason = None
    blocked_reason_code = None
    if is_banned:
        blocked_reason = (
            "The user's global tournament ban prevents restoring an active status."
        )
        blocked_reason_code = "global_tournament_ban"
    elif restoration_blocked_reason is not None:
        blocked_reason = restoration_blocked_reason
        blocked_reason_code = restoration_blocked_code
    elif not can_change_status:
        blocked_reason = (
            "No participant status changes are available in the current workflow state."
        )
        blocked_reason_code = "no_available_status"
    return available_statuses, AdminTournamentParticipantCapabilities(
        can_remove=can_remove,
        can_change_status=can_change_status,
        blocked_reason=blocked_reason,
        blocked_reason_code=blocked_reason_code,
    )


async def _serialize_admin_participant(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    participant: TournamentParticipant,
    user: User,
    profile: PlayerProfile | None,
) -> AdminTournamentParticipantResponse:
    available_statuses, capabilities = await _participant_capability_state(
        db_session,
        tournament=tournament,
        participant=participant,
        user=user,
    )
    return AdminTournamentParticipantResponse(
        id=participant.id,
        tournament_id=participant.tournament_id,
        user_id=participant.user_id,
        display_name=(profile.display_name if profile is not None else user.display_name),
        handle=profile.handle if profile is not None else None,
        status=participant.status,
        entry_type=participant.entry_type,
        team_name=participant.team_name,
        moderation_note=participant.moderation_note,
        moderated_at=participant.moderated_at,
        moderated_by_user_id=participant.moderated_by_user_id,
        created_at=participant.created_at,
        available_statuses=available_statuses,
        capabilities=capabilities,
        tournament_participation_ban=(
            AdminTournamentParticipationBanSummary(
                active=True,
                reason=user.tournament_ban_reason,
                created_at=user.tournament_banned_at,
                actor_user_id=user.tournament_banned_by_user_id,
            )
            if user_is_tournament_banned(user)
            else None
        ),
    )


async def _participant_bundle(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    participant_id: str,
) -> tuple[TournamentParticipant, User, PlayerProfile | None]:
    row = (
        await db_session.execute(
            select(TournamentParticipant, User, PlayerProfile)
            .join(User, User.id == TournamentParticipant.user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .where(
                TournamentParticipant.tournament_id == tournament_id,
                TournamentParticipant.id == participant_id,
            )
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")
    participant, user, profile = row
    return participant, user, profile


async def _serialize_participant_id(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    participant_id: str,
) -> AdminTournamentParticipantResponse:
    participant, user, profile = await _participant_bundle(
        db_session,
        tournament_id=tournament.id,
        participant_id=participant_id,
    )
    return await _serialize_admin_participant(
        db_session,
        tournament=tournament,
        participant=participant,
        user=user,
        profile=profile,
    )


def _admin_ban_capabilities(active: bool) -> AdminTournamentBanCapabilities:
    return AdminTournamentBanCapabilities(
        can_ban=not active,
        can_unban=active,
        blocked_reason=(
            "An active tournament participation ban already exists."
            if active
            else None
        ),
        blocked_reason_code="ban_already_active" if active else None,
    )


def _ban_response(
    preview,
    *,
    changed_at: datetime | None = None,
    changed_participations: int = 0,
) -> AdminTournamentBanResponse:
    return AdminTournamentBanResponse(
        user_id=preview.user_id,
        active=preview.active,
        reason=preview.reason,
        created_at=preview.created_at,
        changed_at=changed_at or preview.created_at,
        actor_user_id=preview.actor_user_id,
        preview_token=preview.preview_token,
        requires_confirmation=True,
        active_participation_count=len(preview.participations),
        planned_participations=[
            AdminTournamentBanParticipationReference(**item.as_dict())
            for item in preview.planned_participations
        ],
        remaining_participations=[
            AdminTournamentBanParticipationReference(**item.as_dict())
            for item in preview.remaining_participations
        ],
        changed_participations=changed_participations,
        capabilities=_admin_ban_capabilities(preview.active),
    )


@router.get(
    "/tournaments/{slug}/participants",
    response_model=AdminTournamentParticipantsListResponse,
)
async def admin_list_tournament_participants(
    slug: str,
    participant_id: str | None = Query(default=None, min_length=1, max_length=36),
    search: str | None = Query(default=None, max_length=120),
    participant_status: str | None = Query(
        default=None,
        alias="status",
        pattern="^(registered|confirmed|checked_in|withdrawn|disqualified)$",
    ),
    limit: int = Query(default=PARTICIPANT_LIST_DEFAULT_LIMIT, ge=1, le=PARTICIPANT_LIST_MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentParticipantsListResponse:
    _ensure_admin(auth_session)
    tournament = await get_tournament_or_404(db_session, slug)
    filters = [TournamentParticipant.tournament_id == tournament.id]
    if participant_id is not None:
        filters.append(TournamentParticipant.id == participant_id)
    normalized_search = (search or "").strip().casefold()
    if normalized_search:
        pattern = f"%{normalized_search}%"
        filters.append(
            or_(
                func.lower(PlayerProfile.display_name).like(pattern),
                func.lower(PlayerProfile.handle).like(pattern),
                func.lower(User.display_name).like(pattern),
            )
        )
    if participant_status:
        filters.append(TournamentParticipant.status == participant_status)

    total = int(
        await db_session.scalar(
            select(func.count())
            .select_from(TournamentParticipant)
            .join(User, User.id == TournamentParticipant.user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .where(*filters)
        )
        or 0
    )
    rows = (
        await db_session.execute(
            select(TournamentParticipant, User, PlayerProfile)
            .join(User, User.id == TournamentParticipant.user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .where(*filters)
            .order_by(TournamentParticipant.created_at.asc(), TournamentParticipant.id.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = [
        await _serialize_admin_participant(
            db_session,
            tournament=tournament,
            participant=participant,
            user=user,
            profile=profile,
        )
        for participant, user, profile in rows
    ]
    can_add = can_organizer_manage_participants(tournament.status)
    blocked_reason = None
    blocked_reason_code = None
    if can_add:
        has_locked_roster = await tournament_has_locked_deadlock_roster(
            db_session,
            tournament=tournament,
        )
        try:
            ensure_deadlock_registration_changes_allowed(
                format_slug=tournament.format_slug,
                has_locked_deadlock_roster=has_locked_roster,
            )
            if await _has_matches(db_session, tournament_id=tournament.id):
                blocked_reason_code = "matches_exist"
                raise TournamentWorkflowError(
                    "Tournament participants cannot be added after matches are created."
                )
        except TournamentWorkflowError as exc:
            can_add = False
            blocked_reason = str(exc)
            if blocked_reason_code is None:
                blocked_reason_code = "locked_roster"
    else:
        blocked_reason = "Participants can only be added before the tournament starts."
        blocked_reason_code = (
            "tournament_terminal"
            if tournament.status in {"completed", "cancelled"}
            else "registration_closed"
        )
    return AdminTournamentParticipantsListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(items) < total,
        capabilities=AdminTournamentParticipantsCapabilities(
            can_add=can_add,
            blocked_reason=blocked_reason,
            blocked_reason_code=blocked_reason_code,
        ),
    )


@router.post(
    "/tournaments/{slug}/participants",
    response_model=AdminTournamentParticipantResponse,
    status_code=status.HTTP_201_CREATED,
)
async def admin_add_tournament_participant(
    slug: str,
    payload: AdminTournamentParticipantAddRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentParticipantResponse:
    _ensure_admin(auth_session)
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    if not can_organizer_manage_participants(tournament.status):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Participants can only be added before the tournament starts.",
        )
    try:
        ensure_deadlock_registration_changes_allowed(
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if await _has_matches(db_session, tournament_id=tournament.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tournament participants cannot be added after matches are created.",
        )

    target_user = await db_session.scalar(
        select(User)
        .where(User.id == payload.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    try:
        ensure_user_can_participate(target_user)
    except TournamentParticipationBanned as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    await ensure_no_existing_participant(
        db_session,
        tournament_id=tournament.id,
        user_id=target_user.id,
    )
    entry_type = payload.entry_type
    team_name = normalized_team_name(entry_type, payload.team_name)
    try:
        await ensure_participant_join_limits(
            db_session,
            tournament=tournament,
            user_id=target_user.id,
        )
        participant = await create_participant(
            db_session,
            tournament=tournament,
            user=target_user,
            entry_type=entry_type,
            team_name=team_name,
        )
    except TournamentParticipationBanned as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="admin.tournament.participant.add",
        subject_type="tournament_participant",
        subject_id=participant.id,
        payload={
            "tournament_slug": tournament.slug,
            "user_id": target_user.id,
            "entry_type": participant.entry_type,
            "note": payload.note.strip() if payload.note else None,
        },
    )
    tournament.updated_at = auth_session.now
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    await db_session.refresh(participant)
    return await _serialize_participant_id(
        db_session,
        tournament=tournament,
        participant_id=participant.id,
    )


async def _admin_change_participant_status(
    *,
    db_session: AsyncSession,
    tournament: Tournament,
    participant: TournamentParticipant,
    actor_user_id: str,
    next_status: str,
    moderation_note: str | None,
    now: datetime,
    action: str,
) -> None:
    previous_status = participant.status
    previous_note = participant.moderation_note
    next_note = (moderation_note or "").strip() or None
    # The caller holds Tournament. Inactive transitions serialize with a ban
    # there and must not wait on a voter holding User during a ready vote.
    if not participant_status_is_inactive(next_status):
        user = await db_session.scalar(
            select(User)
            .where(User.id == participant.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
        if user_is_tournament_banned(user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account is not eligible to participate in tournaments.",
            )
    restoring = participant_status_is_inactive(
        previous_status
    ) and not participant_status_is_inactive(next_status)
    if restoring:
        try:
            ensure_participant_restoration_allowed(
                tournament_status=tournament.status,
                has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                    db_session,
                    tournament=tournament,
                ),
                has_matches=await _has_matches(db_session, tournament_id=tournament.id),
            )
        except TournamentWorkflowError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    try:
        updated_status = transition_participant_status(previous_status, next_status)
    except TournamentWorkflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    if updated_status == previous_status and next_note == previous_note:
        return

    if restoring:
        try:
            await claim_slot_for_existing_participant(
                db_session,
                tournament_id=tournament.id,
                participant=participant,
                max_participants=tournament.max_participants,
                claimed_at=now,
            )
        except TournamentWorkflowError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    participant.status = updated_status
    participant.moderation_note = next_note
    participant.moderated_at = now
    participant.moderated_by_user_id = actor_user_id
    if (
        is_solo_tournament_format(tournament.format_slug)
        and participant_status_is_inactive(updated_status)
        and not participant_status_is_inactive(previous_status)
    ):
        await prune_participant_from_active_ready_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=actor_user_id,
            now=now,
            participant_status=updated_status,
        )
        await prune_participant_from_active_captain_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=actor_user_id,
            now=now,
            participant_status=updated_status,
        )
        await release_participant_slot(db_session, participant_id=participant.id)
        await release_active_commitments(
            db_session,
            tournament_id=tournament.id,
            user_ids=[participant.user_id],
            released_at=now,
            release_reason=f"participant_{updated_status}",
        )

    await write_audit_log(
        db_session,
        actor_user_id=actor_user_id,
        action=action,
        subject_type="tournament_participant",
        subject_id=participant.id,
        payload={
            "tournament_slug": tournament.slug,
            "user_id": participant.user_id,
            "from_status": previous_status,
            "to_status": participant.status,
            "moderation_note": participant.moderation_note,
        },
    )
    tournament.updated_at = now


@router.patch(
    "/tournaments/{slug}/participants/{participant_id}",
    response_model=AdminTournamentParticipantResponse,
)
async def admin_moderate_tournament_participant(
    slug: str,
    participant_id: str,
    payload: AdminTournamentParticipantModerationRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentParticipantResponse:
    _ensure_admin(auth_session)
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    try:
        ensure_organizer_can_moderate_participants(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    participant = await get_participant_or_404(
        db_session,
        tournament_id=tournament.id,
        participant_id=participant_id,
    )
    await _admin_change_participant_status(
        db_session=db_session,
        tournament=tournament,
        participant=participant,
        actor_user_id=auth_session.user.id,
        next_status=payload.status,
        moderation_note=payload.moderation_note,
        now=auth_session.now,
        action="admin.tournament.participant.moderate",
    )
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    return await _serialize_participant_id(
        db_session,
        tournament=tournament,
        participant_id=participant.id,
    )


@router.delete(
    "/tournaments/{slug}/participants/{participant_id}",
    response_model=AdminTournamentParticipantResponse,
)
async def admin_remove_tournament_participant(
    slug: str,
    participant_id: str,
    payload: AdminTournamentParticipantRemoveRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentParticipantResponse:
    _ensure_admin(auth_session)
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    try:
        ensure_organizer_can_moderate_participants(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    participant = await get_participant_or_404(
        db_session,
        tournament_id=tournament.id,
        participant_id=participant_id,
    )
    if participant_status_is_inactive(participant.status):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The participant is already inactive.",
        )
    await _admin_change_participant_status(
        db_session=db_session,
        tournament=tournament,
        participant=participant,
        actor_user_id=auth_session.user.id,
        next_status="disqualified",
        moderation_note=payload.note,
        now=auth_session.now,
        action="admin.tournament.participant.remove",
    )
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    return await _serialize_participant_id(
        db_session,
        tournament=tournament,
        participant_id=participant.id,
    )


@router.get(
    "/users/{user_id}/tournament-ban",
    response_model=AdminTournamentBanResponse,
)
async def admin_get_tournament_ban(
    user_id: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentBanResponse:
    _ensure_admin(auth_session)
    user = await db_session.scalar(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    preview = await tournament_ban_preview(db_session, user=user)
    return _ban_response(preview)


@router.post(
    "/users/{user_id}/tournament-ban",
    response_model=AdminTournamentBanResponse,
)
async def admin_set_tournament_ban(
    user_id: str,
    payload: AdminTournamentBanMutationRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentBanResponse:
    _ensure_admin(auth_session)
    try:
        mutation = await apply_tournament_ban(
            db_session,
            user_id=user_id,
            actor_user_id=auth_session.user.id,
            reason=payload.reason,
            expected_preview_token=payload.preview_token,
            confirmed=payload.confirmed,
            now=auth_session.now,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TournamentBanAlreadyActive as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "tournament_ban_already_active", "message": str(exc)},
        ) from exc
    except TournamentBanConfirmationRequired as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "tournament_ban_confirmation_required", "message": str(exc)},
        ) from exc
    except TournamentBanImpactChanged as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "tournament_ban_preview_stale", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_tournament_ban_reason", "message": str(exc)},
        ) from exc
    await db_session.commit()
    # Participation changes affect the list projections and private membership
    # generation only for tournaments whose participant rows were disqualified.
    for tournament_id, tournament_slug in zip(
        mutation.changed_tournament_ids,
        mutation.changed_tournament_slugs,
        strict=True,
    ):
        await _refresh_tournament_profile_access_after_commit(tournament_slug)
        await refresh_tournament_list_read_model_after_commit(tournament_id)
        invalidate_tournament_runtime_caches(tournament_id)
    return _ban_response(
        mutation.preview,
        changed_at=auth_session.now,
        changed_participations=mutation.affected_participations,
    )


@router.delete(
    "/users/{user_id}/tournament-ban",
    response_model=AdminTournamentBanResponse,
)
async def admin_clear_tournament_ban(
    user_id: str,
    payload: AdminTournamentBanMutationRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentBanResponse:
    _ensure_admin(auth_session)
    try:
        mutation = await clear_tournament_ban(
            db_session,
            user_id=user_id,
            actor_user_id=auth_session.user.id,
            reason=payload.reason,
            expected_preview_token=payload.preview_token,
            confirmed=payload.confirmed,
            now=auth_session.now,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TournamentBanNotActive as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "tournament_ban_not_active", "message": str(exc)},
        ) from exc
    except TournamentBanConfirmationRequired as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "tournament_ban_confirmation_required", "message": str(exc)},
        ) from exc
    except TournamentBanImpactChanged as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "tournament_ban_preview_stale", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_tournament_ban_reason", "message": str(exc)},
        ) from exc
    await db_session.commit()
    return _ban_response(
        mutation.preview,
        changed_at=auth_session.now,
    )
