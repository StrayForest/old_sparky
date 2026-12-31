from __future__ import annotations

import csv
from datetime import datetime
import hashlib
import io
import json
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy import and_, case, delete, exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.api.pagination import (
    TOURNAMENT_LIST_DEFAULT_LIMIT,
    TOURNAMENT_LIST_MAX_LIMIT,
    set_pagination_headers,
)
from apps.platform_api.app.api.schemas import (
    AdminAuditLogResponse,
    AdminAuditLogExportItem,
    AdminAuditLogExportResponse,
    AdminAnalyticsResponse,
    AdminOverviewResponse,
    AdminPreprodCleanupRequest,
    AdminPreprodCleanupResponse,
    AdminPreprodCleanupCapabilitiesResponse,
    AdminPreprodCleanupPreviewRequest,
    AdminPreprodCleanupPreviewResponse,
    AdminPreprodTestRunResponse,
    AdminRosterAddPlayerRequest,
    AdminRosterChangeCaptainRequest,
    AdminRosterMovePlayerRequest,
    AdminRosterRemovePlayerRequest,
    AdminRosterReplacePlayerRequest,
    AdminRosterResponse,
    AdminTournamentResponse,
    AdminTournamentDeleteRequest,
    AdminTournamentOverrideRequest,
    AdminUserCapabilitiesResponse,
    AdminUserResponse,
    AdminUserTournamentCreditsUpdateRequest,
    AdminUserRoleUpdateRequest,
)
from python_packages.platform_domain.tournaments import (
    available_tournament_statuses,
)
from python_packages.platform_infra.audit import write_audit_log
from python_packages.platform_infra.db import get_db_session
from python_packages.platform_infra.media.hard_delete import (
    MediaCleanupRequired,
    purge_deleted_media_metadata,
)
from python_packages.platform_infra.models import (
    AuditLog,
    AdminTournamentTestFixture,
    AdminTournamentTestPlayer,
    PreprodTestRun,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentMatch,
    TournamentTeam,
    TournamentTeamMember,
    Role,
    User,
    UserRole,
    TournamentParticipant,
)
from python_packages.platform_infra.object_storage import get_object_storage, object_key_from_upload_url
from python_packages.platform_infra.security import (
    get_authenticated_session,
    invalidate_user_session_cache,
    invalidate_user_sessions,
)
from python_packages.platform_infra.tournament_names import (
    lock_tournament_name,
    public_tournament_name_exists,
)
from apps.platform_api.app.services.tournament_workflow import (
    mark_ready_check_closed,
    supersede_published_deadlock_assignment_run_for_tournament,
)
from apps.platform_api.app.services.deadlock_ready_profiles import freeze_ready_profiles
from apps.platform_api.app.services.player_commitments import (
    PlayerCommitmentConflict,
    ensure_commitment_dates_available,
    is_commitment_conflict,
    reactivate_viable_tournament_commitments,
    release_active_commitments,
)
from apps.platform_api.app.services.tournament_read_models import (
    delete_tournament_read_models,
    refresh_tournament_read_models,
)
from apps.platform_api.app.services.tournament_catalog_read_models import (
    refresh_tournament_list_read_model_after_commit,
)
from apps.platform_api.app.services.tournament_profile_access import (
    delete_tournament_profile_access_state,
)
from apps.platform_api.app.services.admin_roster import (
    AdminRosterError,
    load_admin_roster_snapshot,
    mutate_admin_roster,
    public_roster_snapshot,
)
from apps.platform_api.app.services.admin_analytics import (
    admin_tournament_attention_predicate as admin_tournament_attention_filter,
    admin_tournament_critical_attention_predicate,
    load_admin_analytics,
)
from apps.platform_api.app.services.mutation_idempotency import (
    bind_mutation_idempotency_resource,
    mutation_payload_fingerprint,
    request_idempotency_key,
    reserve_mutation_idempotency,
)
from apps.platform_api.app.services.tournament_runtime_cache import (
    invalidate_tournament_runtime_caches,
)
from apps.platform_api.app.services.user_account_read_models import (
    delete_user_account_read_model,
)

router = APIRouter()
PREPROD_CLEANUP_CHUNK_SIZE = 10_000
ADMIN_AUDIT_EXPORT_MAX_ROWS = 10_000
ADMIN_AUDIT_SENSITIVE_KEY = re.compile(
    r"(?:password|secret|token|cookie|authorization|credential|email|phone|contact|"
    r"steam(?:_?id)?|discord|session|invite(?:_?code)?|verification(?:_?code)?)",
    re.IGNORECASE,
)
ADMIN_AUDIT_EMAIL = re.compile(
    r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w.-])"
)
INACTIVE_PARTICIPANT_STATUSES = ("withdrawn", "disqualified")


def ensure_admin_role(auth_session) -> None:
    if "admin" not in auth_session.role_slugs and "superadmin" not in auth_session.role_slugs:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin role is required.")


def ensure_superadmin_role(auth_session) -> None:
    if "superadmin" not in auth_session.role_slugs:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superadmin role is required.")


async def role_slugs_for_users(
    db_session: AsyncSession,
    user_ids: list[str],
) -> dict[str, list[str]]:
    if not user_ids:
        return {}
    rows = (
        await db_session.execute(
            select(UserRole.user_id, Role.slug)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.user_id.in_(user_ids))
        )
    ).all()
    roles_by_user = {user_id: [] for user_id in user_ids}
    for user_id, role_slug in rows:
        roles_by_user.setdefault(str(user_id), []).append(str(role_slug))
    return {user_id: sorted(role_slugs) for user_id, role_slugs in roles_by_user.items()}


def preprod_run_user_ids(run: PreprodTestRun) -> set[str]:
    report = dict(run.report or {})
    raw_ids = report.get("user_ids") or []
    return {str(user_id) for user_id in raw_ids if str(user_id).strip()}


def preprod_run_tournament_ids(run: PreprodTestRun) -> set[str]:
    report = dict(run.report or {})
    raw_ids = set(report.get("tournament_ids") or [])
    for key in ("tournament_id", "targeted_tournament_id", "scale_tournament_id"):
        value = report.get(key)
        if value:
            raw_ids.add(value)
    return {str(tournament_id) for tournament_id in raw_ids if str(tournament_id).strip()}


def preprod_run_inventory_is_incomplete(run: PreprodTestRun) -> bool:
    report_value = run.report
    if report_value is None:
        report: dict[str, object] = {}
    elif isinstance(report_value, dict):
        report = report_value
    else:
        return True

    for key in ("user_ids", "tournament_ids"):
        raw_ids = report.get(key)
        if raw_ids is None:
            continue
        if not isinstance(raw_ids, list) or any(
            not isinstance(value, str) or not value.strip() or value != value.strip()
            for value in raw_ids
        ):
            return True

    for key in ("tournament_id", "targeted_tournament_id", "scale_tournament_id"):
        value = report.get(key)
        if value is not None and (
            not isinstance(value, str) or not value.strip() or value != value.strip()
        ):
            return True

    return False


def preprod_cleanup_chunks(values: set[str]) -> list[list[str]]:
    ordered = sorted(values)
    return [
        ordered[index:index + PREPROD_CLEANUP_CHUNK_SIZE]
        for index in range(0, len(ordered), PREPROD_CLEANUP_CHUNK_SIZE)
    ]


async def count_existing_ids(
    db_session: AsyncSession,
    model,
    ids: set[str],
) -> int:
    total = 0
    for chunk in preprod_cleanup_chunks(ids):
        total += int(
            await db_session.scalar(
                select(func.count()).select_from(model).where(model.id.in_(chunk))
            )
            or 0
        )
    return total


def _preprod_scope_conflict(
    code: str,
    message: str,
    **context: object,
) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": code, "message": message, **context},
    )


async def _load_preprod_cleanup_runs(
    db_session: AsyncSession,
    *,
    scope: str,
    marker: str | None,
    lock: bool = False,
) -> list[PreprodTestRun]:
    statement = select(PreprodTestRun)
    if scope == "all":
        statement = statement.where(PreprodTestRun.status != "cleaned")
    else:
        statement = statement.where(PreprodTestRun.marker == marker)
    statement = statement.order_by(PreprodTestRun.created_at.desc(), PreprodTestRun.marker.desc())
    if lock:
        statement = statement.with_for_update()
    runs = list((await db_session.scalars(statement)).all())
    if scope == "marker" and not runs:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preprod test run not found.")
    if scope == "marker" and runs[0].status == "cleaned":
        raise _preprod_scope_conflict(
            "preprod_run_already_cleaned",
            "This preprod run is already cleaned.",
        )
    if any(run.status == "running" for run in runs):
        raise _preprod_scope_conflict(
            "preprod_run_active",
            "An active preprod run cannot be cleaned.",
        )
    if any(preprod_run_inventory_is_incomplete(run) for run in runs):
        raise _preprod_scope_conflict(
            "preprod_inventory_incomplete",
            "A preprod run has no complete identity inventory and cannot be cleaned safely.",
        )
    return runs


async def _count_preprod_scoped_rows(
    db_session: AsyncSession,
    model,
    *,
    tournament_ids: set[str],
    user_ids: set[str],
    active_only: bool = False,
) -> int:
    criteria = []
    if tournament_ids:
        criteria.append(model.tournament_id.in_(sorted(tournament_ids)))
    if user_ids:
        criteria.append(model.user_id.in_(sorted(user_ids)))
    if not criteria:
        return 0
    conditions = [or_(*criteria)]
    if active_only:
        conditions.append(TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES))
    return int(
        await db_session.scalar(
            select(func.count()).select_from(model).where(*conditions)
        )
        or 0
    )


async def _count_preprod_user_memberships_outside_scope(
    db_session: AsyncSession,
    model,
    *,
    user_ids: set[str],
    tournament_ids: set[str],
) -> tuple[int, set[str]]:
    if not user_ids:
        return 0, set()

    statement = select(model.tournament_id).where(model.user_id.in_(sorted(user_ids)))
    if tournament_ids:
        statement = statement.where(model.tournament_id.not_in(sorted(tournament_ids)))
    rows = (await db_session.scalars(statement)).all()
    tournament_ids_outside_scope = {str(tournament_id) for tournament_id in rows}
    return len(rows), tournament_ids_outside_scope


async def _build_preprod_cleanup_preview(
    db_session: AsyncSession,
    *,
    scope: str,
    marker: str | None,
    runs: list[PreprodTestRun],
    lock_targets: bool = False,
    can_cleanup: bool = False,
) -> AdminPreprodCleanupPreviewResponse:
    user_ids: set[str] = set()
    tournament_ids: set[str] = set()
    run_facts: list[dict[str, object]] = []
    for run in runs:
        users_for_run = preprod_run_user_ids(run)
        tournaments_for_run = preprod_run_tournament_ids(run)
        user_ids.update(users_for_run)
        tournament_ids.update(tournaments_for_run)
        run_facts.append({
            "id": str(run.id),
            "marker": run.marker,
            "status": run.status,
            "updated_at": run.updated_at.isoformat() if run.updated_at else None,
            "users": sorted(users_for_run),
            "tournaments": sorted(tournaments_for_run),
        })

    if lock_targets:
        if tournament_ids:
            list((await db_session.scalars(
                select(Tournament.id)
                .where(Tournament.id.in_(sorted(tournament_ids)))
                .order_by(Tournament.id)
                .with_for_update()
            )).all())
        if user_ids:
            list((await db_session.scalars(
                select(User.id)
                .where(User.id.in_(sorted(user_ids)))
                .order_by(User.id)
                .with_for_update()
            )).all())

    protected_tournaments: set[str] = set()
    if tournament_ids:
        protected_tournaments.update((await db_session.scalars(
            select(AdminTournamentTestFixture.tournament_id).where(
                AdminTournamentTestFixture.tournament_id.in_(sorted(tournament_ids))
            )
        )).all())
        protected_tournaments.update((await db_session.scalars(
            select(Tournament.id).where(
                Tournament.id.in_(sorted(tournament_ids)),
                Tournament.admin_test_fixture.is_(True),
            )
        )).all())
    protected_fake_users: set[str] = set()
    if user_ids:
        protected_fake_users.update((await db_session.scalars(
            select(AdminTournamentTestPlayer.user_id).where(
                AdminTournamentTestPlayer.user_id.in_(sorted(user_ids))
            )
        )).all())
    if protected_tournaments or protected_fake_users:
        raise _preprod_scope_conflict(
            "manual_test_fixture_requires_fixture_cleanup",
            "Удалите тестовый турнир и его синтетические аккаунты через раздел ручного тестирования.",
        )

    outside_participant_count, outside_participant_tournaments = (
        await _count_preprod_user_memberships_outside_scope(
            db_session,
            TournamentParticipant,
            user_ids=user_ids,
            tournament_ids=tournament_ids,
        )
    )
    outside_team_member_count, outside_team_member_tournaments = (
        await _count_preprod_user_memberships_outside_scope(
            db_session,
            TournamentTeamMember,
            user_ids=user_ids,
            tournament_ids=tournament_ids,
        )
    )
    outside_tournament_ids = outside_participant_tournaments | outside_team_member_tournaments
    if outside_tournament_ids:
        raise _preprod_scope_conflict(
            "preprod_user_memberships_outside_scope",
            "Очистка заблокирована: тестовые аккаунты связаны с турнирами вне выбранного PREPROD scope.",
            participant_memberships=outside_participant_count,
            team_member_memberships=outside_team_member_count,
            tournaments=len(outside_tournament_ids),
        )

    participant_count = await _count_preprod_scoped_rows(
        db_session,
        TournamentParticipant,
        tournament_ids=tournament_ids,
        user_ids=user_ids,
    )
    active_participant_count = await _count_preprod_scoped_rows(
        db_session,
        TournamentParticipant,
        tournament_ids=tournament_ids,
        user_ids=user_ids,
        active_only=True,
    )
    team_count = await _count_preprod_scoped_rows(
        db_session,
        TournamentTeam,
        tournament_ids=tournament_ids,
        user_ids=set(),
    )
    team_member_count = await _count_preprod_scoped_rows(
        db_session,
        TournamentTeamMember,
        tournament_ids=tournament_ids,
        user_ids=user_ids,
    )
    match_count = await _count_preprod_scoped_rows(
        db_session,
        TournamentMatch,
        tournament_ids=tournament_ids,
        user_ids=set(),
    )
    audit_conditions = []
    if user_ids:
        audit_conditions.append(AuditLog.actor_user_id.in_(sorted(user_ids)))
    subject_ids = user_ids | tournament_ids
    if subject_ids:
        audit_conditions.append(AuditLog.subject_id.in_(sorted(subject_ids)))
    audit_count = 0
    if audit_conditions:
        audit_count = int(
            await db_session.scalar(
                select(func.count()).select_from(AuditLog).where(or_(*audit_conditions))
            )
            or 0
        )

    counts = {
        "runs_count": len(runs),
        "users_count": await count_existing_ids(db_session, User, user_ids),
        "tournaments_count": await count_existing_ids(db_session, Tournament, tournament_ids),
        "participants_count": participant_count,
        "active_participants_count": active_participant_count,
        "teams_count": team_count,
        "team_members_count": team_member_count,
        "matches_count": match_count,
        "audit_logs_count": audit_count,
    }
    fingerprint_payload = {
        "scope": scope,
        "marker": marker,
        "runs": run_facts,
        "user_ids": sorted(user_ids),
        "tournament_ids": sorted(tournament_ids),
        "counts": counts,
    }
    scope_fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return AdminPreprodCleanupPreviewResponse(
        scope=scope,
        marker=marker,
        scope_fingerprint=scope_fingerprint,
        markers=[run.marker for run in runs],
        capabilities=AdminPreprodCleanupCapabilitiesResponse(can_cleanup=can_cleanup),
        **counts,
    )


async def delete_by_ids(
    db_session: AsyncSession,
    model,
    ids: set[str],
) -> int:
    total = 0
    for chunk in preprod_cleanup_chunks(ids):
        statement = delete(model).where(model.id.in_(chunk))
        if model is Tournament:
            statement = statement.where(Tournament.admin_test_fixture.is_(False))
        result = await db_session.execute(statement)
        total += int(result.rowcount or 0)
    return total


def serialize_preprod_run(run: PreprodTestRun) -> AdminPreprodTestRunResponse:
    return AdminPreprodTestRunResponse(
        marker=run.marker,
        status=run.status,
        origin=run.origin,
        requested_users=int(run.requested_users or 0),
        created_users=int(run.created_users or 0),
        tournaments_created=int(run.tournaments_created or 0),
        active_participants=int(run.active_participants or 0),
        teams_count=int(run.teams_count or 0),
        matches_count=int(run.matches_count or 0),
        report_path=run.report_path,
        report=dict(run.report or {}),
        cleanup_state=dict(run.cleanup_state or {}),
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def serialize_user(
    user: User,
    role_slugs: list[str],
    *,
    actor_role_slugs: list[str],
) -> AdminUserResponse:
    is_admin = "admin" in role_slugs or "superadmin" in role_slugs
    return AdminUserResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        status=user.status,
        created_at=user.created_at,
        roles=sorted(role_slugs),
        can_create_public_tournaments=is_admin or int(user.public_tournament_credits or 0) > 0,
        public_tournament_credits=int(user.public_tournament_credits or 0),
        private_tournament_credits=int(user.private_tournament_credits or 0),
        tournament_banned=user.tournament_banned_at is not None,
        capabilities=AdminUserCapabilitiesResponse(
            can_change_admin_role="superadmin" in actor_role_slugs,
        ),
    )


def admin_tournament_recovery_hint(
    *,
    tournament: Tournament,
    match_count: int,
    unfinished_match_count: int,
    has_locked_deadlock_roster: bool,
) -> str | None:
    if tournament.status in {"completed", "cancelled"} and match_count:
        return "Reopen the tournament to in_progress if the organizer needs to repair results or unwind the bracket."
    if tournament.status == "in_progress" and match_count:
        return "Organizer-side match reporting, bracket progression, and latest-round recovery are available from tournament detail."
    if tournament.status == "registration_closed" and has_locked_deadlock_roster:
        return "The locked Deadlock roster can be handed off into match staging from tournament detail."
    if tournament.status == "registration_open" and has_locked_deadlock_roster:
        return "The Deadlock roster is already locked, so organizer-side registration and roster edits remain frozen despite the earlier tournament status."
    if tournament.status == "completed" and not unfinished_match_count and not match_count:
        return "This tournament completed without staged matches. Reopen only if the organizer needs to add bracket data retroactively."
    return None


def admin_tournament_override_warning(
    *,
    tournament: Tournament,
    unfinished_match_count: int,
    has_locked_deadlock_roster: bool,
) -> str | None:
    if tournament.status in {"completed", "cancelled"} and unfinished_match_count:
        return f"Terminal state is currently freezing organizer workflow while {unfinished_match_count} match(es) are still unresolved."
    if has_locked_deadlock_roster and tournament.status == "registration_open":
        return "A locked Deadlock roster still blocks organizer-side registration and roster edits even though the tournament status was moved earlier."
    if tournament.visibility == "invite_only":
        return "Invite-only visibility removes the tournament from the public hub and limits roster/bracket reads to participants, the organizer, or platform admins."
    return None


def admin_tournament_attention_reasons(
    *,
    tournament: Tournament,
    match_count: int,
    unfinished_match_count: int,
    has_locked_deadlock_roster: bool,
) -> list[str]:
    reasons: list[str] = []
    if tournament.visibility == "invite_only":
        reasons.append("invite_only_visibility")
    if unfinished_match_count > 0:
        reasons.append("unfinished_matches")
    if int(tournament.automation_failure_count or 0) > 0 or bool(
        (tournament.automation_last_error or "").strip()
    ):
        reasons.append("automation_failure")
    if tournament.status == "registration_open" and has_locked_deadlock_roster:
        reasons.append("locked_roster_lifecycle_mismatch")
    if tournament.status == "completed" and match_count == 0:
        reasons.append("completed_without_matches")
    return reasons


def admin_tournament_with_counts_stmt(tournament_page=None):
    participant_counts_stmt = select(
        TournamentParticipant.tournament_id.label("tournament_id"),
        func.count(TournamentParticipant.id).label("participant_count"),
    ).where(
        TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES)
    )
    locked_roster_counts_stmt = select(
        TournamentDeadlockAssignmentRun.tournament_id.label("tournament_id"),
        func.count(TournamentDeadlockAssignmentRun.id).label("locked_roster_count"),
    ).where(TournamentDeadlockAssignmentRun.status == "locked")
    match_stats_stmt = select(
        TournamentMatch.tournament_id.label("tournament_id"),
        func.count(TournamentMatch.id).label("match_count"),
        func.max(TournamentMatch.round_number).label("latest_round_number"),
        func.coalesce(
            func.sum(case((TournamentMatch.status == "completed", 1), else_=0)),
            0,
        ).label("completed_match_count"),
        func.coalesce(
            func.sum(case((TournamentMatch.status == "cancelled", 1), else_=0)),
            0,
        ).label("cancelled_match_count"),
        func.coalesce(
            func.sum(
                case(
                    (TournamentMatch.status.not_in(("completed", "cancelled")), 1),
                    else_=0,
                )
            ),
            0,
        ).label("unfinished_match_count"),
    )
    if tournament_page is not None:
        page_ids = select(tournament_page.c.id)
        participant_counts_stmt = participant_counts_stmt.where(
            TournamentParticipant.tournament_id.in_(page_ids)
        )
        locked_roster_counts_stmt = locked_roster_counts_stmt.where(
            TournamentDeadlockAssignmentRun.tournament_id.in_(page_ids)
        )
        match_stats_stmt = match_stats_stmt.where(
            TournamentMatch.tournament_id.in_(page_ids)
        )

    participant_counts = (
        participant_counts_stmt
        .group_by(TournamentParticipant.tournament_id)
        .subquery()
    )
    locked_roster_counts = (
        locked_roster_counts_stmt
        .group_by(TournamentDeadlockAssignmentRun.tournament_id)
        .subquery()
    )
    match_stats = (
        match_stats_stmt
        .group_by(TournamentMatch.tournament_id)
        .subquery()
    )
    stmt = (
        select(
            Tournament,
            User.display_name.label("organizer_display_name"),
            func.coalesce(participant_counts.c.participant_count, 0).label("participant_count"),
            func.coalesce(locked_roster_counts.c.locked_roster_count, 0).label("locked_roster_count"),
            func.coalesce(match_stats.c.match_count, 0).label("match_count"),
            match_stats.c.latest_round_number.label("latest_round_number"),
            func.coalesce(match_stats.c.completed_match_count, 0).label("completed_match_count"),
            func.coalesce(match_stats.c.cancelled_match_count, 0).label("cancelled_match_count"),
            func.coalesce(match_stats.c.unfinished_match_count, 0).label("unfinished_match_count"),
        )
        .join(User, User.id == Tournament.organizer_user_id)
        .outerjoin(participant_counts, participant_counts.c.tournament_id == Tournament.id)
        .outerjoin(locked_roster_counts, locked_roster_counts.c.tournament_id == Tournament.id)
        .outerjoin(match_stats, match_stats.c.tournament_id == Tournament.id)
    )
    if tournament_page is not None:
        stmt = stmt.join(tournament_page, tournament_page.c.id == Tournament.id)
    return stmt


def serialize_tournament(
    tournament: Tournament,
    organizer_display_name: str,
    participant_count: int,
    *,
    has_locked_deadlock_roster: bool = False,
    match_count: int = 0,
    latest_round_number: int | None = None,
    completed_match_count: int = 0,
    cancelled_match_count: int = 0,
    unfinished_match_count: int = 0,
) -> AdminTournamentResponse:
    attention_reasons = admin_tournament_attention_reasons(
        tournament=tournament,
        match_count=match_count,
        unfinished_match_count=unfinished_match_count,
        has_locked_deadlock_roster=has_locked_deadlock_roster,
    )
    attention_severity = (
        "critical"
        if any(reason != "invite_only_visibility" for reason in attention_reasons)
        else "informational" if attention_reasons else None
    )
    return AdminTournamentResponse(
        id=tournament.id,
        slug=tournament.slug,
        name=tournament.name,
        description=tournament.description,
        visibility=tournament.visibility,
        status=tournament.status,
        format_slug=tournament.format_slug,
        organizer_user_id=tournament.organizer_user_id,
        organizer_display_name=organizer_display_name,
        participant_count=participant_count,
        allowed_ranks=list(tournament.allowed_ranks or []),
        max_participants=tournament.max_participants,
        has_locked_deadlock_roster=has_locked_deadlock_roster,
        registration_starts_at=tournament.registration_starts_at,
        registration_closes_at=tournament.registration_closes_at,
        ready_check_starts_at=tournament.ready_check_starts_at,
        ready_check_ends_at=tournament.ready_check_ends_at,
        captain_selection_starts_at=tournament.captain_selection_starts_at,
        starts_at=tournament.starts_at,
        ends_on=tournament.ends_on,
        match_format=tournament.match_format,
        semifinal_format=tournament.semifinal_format or tournament.match_format,
        final_format=tournament.final_format,
        captain_response_deadline_minutes=tournament.captain_response_deadline_minutes,
        teams_count=tournament.teams_count,
        automation_ready_check_started_at=tournament.automation_ready_check_started_at,
        automation_ready_check_closed_at=tournament.automation_ready_check_closed_at,
        automation_captain_round_started_at=tournament.automation_captain_round_started_at,
        automation_captain_round_finalized_at=tournament.automation_captain_round_finalized_at,
        automation_assignment_generated_at=tournament.automation_assignment_generated_at,
        automation_last_error=tournament.automation_last_error,
        automation_failure_count=int(tournament.automation_failure_count or 0),
        automation_retry_after=tournament.automation_retry_after,
        created_at=tournament.created_at,
        available_next_statuses=list(
            available_tournament_statuses(
                tournament.status,
                format_slug=tournament.format_slug,
                has_locked_deadlock_roster=has_locked_deadlock_roster,
            )
        ),
        match_count=match_count,
        latest_round_number=latest_round_number,
        unfinished_match_count=unfinished_match_count,
        completed_match_count=completed_match_count,
        cancelled_match_count=cancelled_match_count,
        admin_override_warning=admin_tournament_override_warning(
            tournament=tournament,
            unfinished_match_count=unfinished_match_count,
            has_locked_deadlock_roster=has_locked_deadlock_roster,
        ),
        admin_recovery_hint=admin_tournament_recovery_hint(
            tournament=tournament,
            match_count=match_count,
            unfinished_match_count=unfinished_match_count,
            has_locked_deadlock_roster=has_locked_deadlock_roster,
        ),
        attention_reasons=attention_reasons,
        attention_severity=attention_severity,
    )


@router.get("/overview", response_model=AdminOverviewResponse)
async def admin_overview(
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminOverviewResponse:
    ensure_admin_role(auth_session)
    analytics = AdminAnalyticsResponse.model_validate(await load_admin_analytics(db_session))
    return AdminOverviewResponse(
        users_total=analytics.users_total,
        tournaments_total=analytics.tournaments_total,
        tournaments_attention_total=analytics.tournaments_attention_total,
        audit_events_total=analytics.audit_events_total,
        preprod_test_runs_total=analytics.preprod_test_runs_total,
        preprod_test_users_total=analytics.preprod_test_users_total,
        analytics=analytics,
    )


def _admin_audit_actor_kind(audit_log: AuditLog) -> str:
    if audit_log.actor_user_id is not None:
        return "user"
    persisted_kind = getattr(audit_log, "actor_kind", None)
    if persisted_kind in {"user", "deleted_user"}:
        return "deleted_user"
    if persisted_kind == "system":
        return "system"
    return "unknown"


def _redact_audit_text(value: str) -> str:
    return ADMIN_AUDIT_EMAIL.sub("[redacted-email]", value)


def _sanitize_audit_value(value: object, *, key: str | None = None) -> object | None:
    if key is not None and ADMIN_AUDIT_SENSITIVE_KEY.search(key):
        return None
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for raw_key, raw_value in value.items():
            key_text = str(raw_key)
            safe_value = _sanitize_audit_value(raw_value, key=key_text)
            if safe_value is not None:
                sanitized[key_text] = safe_value
        return sanitized
    if isinstance(value, list):
        return [
            safe_value
            for item in value
            if (safe_value := _sanitize_audit_value(item)) is not None
        ]
    if isinstance(value, str):
        return _redact_audit_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _audit_before_after(payload: dict) -> tuple[dict[str, object], dict[str, object]]:
    safe_payload = _sanitize_audit_value(payload)
    if not isinstance(safe_payload, dict):
        return {}, {}

    raw_before = safe_payload.get("before")
    raw_after = safe_payload.get("after")
    before = dict(raw_before) if isinstance(raw_before, dict) else {}
    after = dict(raw_after) if isinstance(raw_after, dict) else {}
    for key, value in safe_payload.items():
        if key.startswith("previous_"):
            changed_key = key.removeprefix("previous_")
            before.setdefault(changed_key, value)
            if changed_key in safe_payload:
                after.setdefault(changed_key, safe_payload[changed_key])
    return before, after


def _admin_audit_filters(
    *,
    search: str | None,
    action: str | None,
    subject_type: str | None,
    subject_id: str | None,
    actor_id: str | None,
    actor_kind: str | None,
    created_from: datetime | None,
    created_to: datetime | None,
) -> list:
    filters = []
    normalized_search = (search or "").strip()
    if normalized_search:
        pattern = f"%{normalized_search}%"
        filters.append(
            or_(
                AuditLog.action.ilike(pattern),
                AuditLog.subject_type.ilike(pattern),
                AuditLog.subject_id.ilike(pattern),
                User.display_name.ilike(pattern),
                User.email.ilike(pattern),
            )
        )
    if action:
        filters.append(AuditLog.action == action.strip())
    if subject_type:
        filters.append(AuditLog.subject_type == subject_type.strip())
    if subject_id:
        filters.append(AuditLog.subject_id == subject_id.strip())
    if actor_id:
        filters.append(AuditLog.actor_user_id == actor_id.strip())
    if actor_kind:
        actor_kind_column = AuditLog.actor_kind
        if actor_kind == "user":
            filters.append(AuditLog.actor_user_id.is_not(None))
        elif actor_kind == "deleted_user":
            filters.append(
                and_(
                    AuditLog.actor_user_id.is_(None),
                    actor_kind_column.in_(("user", "deleted_user")),
                )
            )
        elif actor_kind == "system":
            filters.append(
                and_(
                    AuditLog.actor_user_id.is_(None),
                    actor_kind_column == "system",
                )
            )
        else:
            filters.append(
                and_(
                    AuditLog.actor_user_id.is_(None),
                    actor_kind_column.is_(None),
                )
            )
    if created_from is not None:
        filters.append(AuditLog.created_at >= created_from)
    if created_to is not None:
        filters.append(AuditLog.created_at <= created_to)
    return filters


def _validate_audit_time_range(
    created_from: datetime | None,
    created_to: datetime | None,
) -> None:
    if created_from is not None and created_from.tzinfo is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="created_from must include a timezone.",
        )
    if created_to is not None and created_to.tzinfo is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="created_to must include a timezone.",
        )
    if created_from is not None and created_to is not None and created_from > created_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="created_from must not be later than created_to.",
        )


async def _admin_audit_subject_slugs(
    db_session: AsyncSession,
    audit_logs: list[AuditLog],
) -> dict[str, str]:
    tournament_ids = {
        str(audit_log.subject_id)
        for audit_log in audit_logs
        if audit_log.subject_type == "tournament" and audit_log.subject_id
    }
    if not tournament_ids:
        return {}
    rows = (
        await db_session.execute(
            select(Tournament.id, Tournament.slug).where(
                Tournament.id.in_(tournament_ids)
            )
        )
    ).all()
    return {str(tournament_id): str(slug) for tournament_id, slug in rows}


def _serialize_admin_audit_log(
    audit_log: AuditLog,
    *,
    actor_display_name: str | None,
    actor_email: str | None,
    subject_slug: str | None,
) -> AdminAuditLogResponse:
    payload = dict(audit_log.payload or {})
    safe_payload = _sanitize_audit_value(payload)
    if not isinstance(safe_payload, dict):
        safe_payload = {}
    before, after = _audit_before_after(payload)
    actor_kind = _admin_audit_actor_kind(audit_log)
    has_current_actor = audit_log.actor_user_id is not None
    return AdminAuditLogResponse(
        id=audit_log.id,
        action=audit_log.action,
        subject_type=audit_log.subject_type,
        subject_id=audit_log.subject_id,
        payload=safe_payload,
        created_at=audit_log.created_at,
        actor_user_id=audit_log.actor_user_id if has_current_actor else None,
        actor_display_name=actor_display_name if has_current_actor else None,
        actor_email=actor_email if has_current_actor else None,
        actor_kind=actor_kind,
        subject_slug=subject_slug,
        before=before,
        after=after,
    )


async def _load_admin_audit_logs(
    db_session: AsyncSession,
    *,
    filters: list,
    limit: int,
    offset: int = 0,
) -> tuple[list[AdminAuditLogResponse], int]:
    total = int(
        await db_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .outerjoin(User, User.id == AuditLog.actor_user_id)
            .where(*filters)
        )
        or 0
    )
    rows = (
        await db_session.execute(
            select(AuditLog, User.display_name, User.email)
            .outerjoin(User, User.id == AuditLog.actor_user_id)
            .where(*filters)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    audit_logs = [row[0] for row in rows]
    subject_slugs = await _admin_audit_subject_slugs(db_session, audit_logs)
    items = [
        _serialize_admin_audit_log(
            audit_log,
            actor_display_name=actor_display_name,
            actor_email=actor_email,
            subject_slug=subject_slugs.get(str(audit_log.subject_id or "")),
        )
        for audit_log, actor_display_name, actor_email in rows
    ]
    return items, total


def _audit_export_item(item: AdminAuditLogResponse) -> AdminAuditLogExportItem:
    return AdminAuditLogExportItem(
        id=item.id,
        action=item.action,
        subject_type=item.subject_type,
        subject_id=item.subject_id,
        subject_slug=item.subject_slug,
        actor_user_id=item.actor_user_id,
        actor_kind=item.actor_kind,
        created_at=item.created_at,
        before=item.before,
        after=item.after,
    )


def _safe_audit_csv_cell(value: object) -> object:
    if not isinstance(value, str):
        return value
    stripped = value.lstrip(" \t\r\n")
    if stripped and stripped[0] in "=+-@":
        return "'" + value
    if value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


@router.get("/audit-logs", response_model=list[AdminAuditLogResponse])
async def admin_list_audit_logs(
    response: Response,
    search: str | None = Query(default=None, max_length=120),
    action: str | None = Query(default=None, max_length=120),
    subject_type: str | None = Query(default=None, max_length=64),
    subject_id: str | None = Query(default=None, max_length=36),
    actor_id: str | None = Query(default=None, max_length=36),
    actor_kind: str | None = Query(
        default=None,
        pattern="^(user|deleted_user|system|unknown)$",
    ),
    created_from: datetime | None = Query(default=None),
    created_to: datetime | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[AdminAuditLogResponse]:
    ensure_admin_role(auth_session)
    _validate_audit_time_range(created_from, created_to)
    filters = _admin_audit_filters(
        search=search,
        action=action,
        subject_type=subject_type,
        subject_id=subject_id,
        actor_id=actor_id,
        actor_kind=actor_kind,
        created_from=created_from,
        created_to=created_to,
    )
    items, total = await _load_admin_audit_logs(
        db_session,
        filters=filters,
        limit=limit,
        offset=offset,
    )
    set_pagination_headers(
        response,
        total=total,
        limit=limit,
        offset=offset,
        returned=len(items),
    )
    return items


@router.get(
    "/audit-logs/export",
    response_model=AdminAuditLogExportResponse,
)
async def admin_export_audit_logs(
    format: str = Query(pattern="^(csv|json)$"),
    search: str | None = Query(default=None, max_length=120),
    action: str | None = Query(default=None, max_length=120),
    subject_type: str | None = Query(default=None, max_length=64),
    subject_id: str | None = Query(default=None, max_length=36),
    actor_id: str | None = Query(default=None, max_length=36),
    actor_kind: str | None = Query(
        default=None,
        pattern="^(user|deleted_user|system|unknown)$",
    ),
    created_from: datetime | None = Query(default=None),
    created_to: datetime | None = Query(default=None),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response | AdminAuditLogExportResponse:
    ensure_admin_role(auth_session)
    _validate_audit_time_range(created_from, created_to)
    filters = _admin_audit_filters(
        search=search,
        action=action,
        subject_type=subject_type,
        subject_id=subject_id,
        actor_id=actor_id,
        actor_kind=actor_kind,
        created_from=created_from,
        created_to=created_to,
    )
    items, total = await _load_admin_audit_logs(
        db_session,
        filters=filters,
        limit=ADMIN_AUDIT_EXPORT_MAX_ROWS,
    )
    if total > ADMIN_AUDIT_EXPORT_MAX_ROWS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "code": "audit_export_too_large",
                "message": "Narrow the audit filters to export at most 10,000 rows.",
                "total": total,
                "maximum": ADMIN_AUDIT_EXPORT_MAX_ROWS,
            },
        )
    export_items = [_audit_export_item(item) for item in items]
    if format == "json":
        return AdminAuditLogExportResponse(items=export_items, total=total)

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        (
            "id",
            "created_at",
            "actor_kind",
            "actor_user_id",
            "action",
            "subject_type",
            "subject_id",
            "subject_slug",
            "before",
            "after",
        )
    )
    for item in export_items:
        writer.writerow(
            tuple(_safe_audit_csv_cell(value) for value in (
                item.id,
                item.created_at.isoformat(),
                item.actor_kind,
                item.actor_user_id or "",
                item.action,
                item.subject_type,
                item.subject_id or "",
                item.subject_slug or "",
                json.dumps(item.before, ensure_ascii=False, sort_keys=True),
                json.dumps(item.after, ensure_ascii=False, sort_keys=True),
            ))
        )
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="platform-admin-audit.csv"',
            "X-Total-Count": str(total),
        },
    )


@router.get("/audit-logs/{audit_id}", response_model=AdminAuditLogResponse)
async def admin_get_audit_log(
    audit_id: int,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminAuditLogResponse:
    ensure_admin_role(auth_session)
    row = (
        await db_session.execute(
            select(AuditLog, User.display_name, User.email)
            .outerjoin(User, User.id == AuditLog.actor_user_id)
            .where(AuditLog.id == audit_id)
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Audit event not found.",
        )
    audit_log, actor_display_name, actor_email = row
    subject_slugs = await _admin_audit_subject_slugs(db_session, [audit_log])
    return _serialize_admin_audit_log(
        audit_log,
        actor_display_name=actor_display_name,
        actor_email=actor_email,
        subject_slug=subject_slugs.get(str(audit_log.subject_id or "")),
    )


@router.get("/preprod-test-runs", response_model=list[AdminPreprodTestRunResponse])
async def admin_list_preprod_test_runs(
    response: Response,
    status_filter: str | None = Query(
        default=None,
        alias="status",
        pattern="^(running|passed|failed|cleaned)$",
    ),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[AdminPreprodTestRunResponse]:
    ensure_admin_role(auth_session)
    filters = []
    if status_filter is not None:
        filters.append(PreprodTestRun.status == status_filter)
    total = int(
        await db_session.scalar(
            select(func.count()).select_from(PreprodTestRun).where(*filters)
        )
        or 0
    )
    runs = list(
        (
            await db_session.scalars(
                select(PreprodTestRun)
                .where(*filters)
                .order_by(PreprodTestRun.created_at.desc(), PreprodTestRun.marker.desc())
                .offset(offset)
                .limit(limit)
            )
        ).all()
    )
    set_pagination_headers(
        response,
        total=total,
        limit=limit,
        offset=offset,
        returned=len(runs),
    )
    return [serialize_preprod_run(run) for run in runs]


@router.get("/preprod-test-runs/{marker}", response_model=AdminPreprodTestRunResponse)
async def admin_get_preprod_test_run(
    marker: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminPreprodTestRunResponse:
    ensure_admin_role(auth_session)
    run = await db_session.scalar(
        select(PreprodTestRun).where(PreprodTestRun.marker == marker)
    )
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preprod test run not found.")
    return serialize_preprod_run(run)


@router.post(
    "/preprod-test-runs/cleanup/preview",
    response_model=AdminPreprodCleanupPreviewResponse,
)
async def admin_preview_preprod_test_cleanup(
    payload: AdminPreprodCleanupPreviewRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminPreprodCleanupPreviewResponse:
    ensure_admin_role(auth_session)
    runs = await _load_preprod_cleanup_runs(
        db_session,
        scope=payload.scope,
        marker=payload.marker,
    )
    return await _build_preprod_cleanup_preview(
        db_session,
        scope=payload.scope,
        marker=payload.marker,
        runs=runs,
        can_cleanup="superadmin" in auth_session.role_slugs,
    )


async def cleanup_preprod_runs(
    db_session: AsyncSession,
    *,
    scope: str,
    marker: str | None,
    runs: list[PreprodTestRun],
    auth_session,
    note: str,
    scope_fingerprint: str,
) -> AdminPreprodCleanupResponse:
    preview = await _build_preprod_cleanup_preview(
        db_session,
        scope=scope,
        marker=marker,
        runs=runs,
        lock_targets=True,
        can_cleanup=True,
    )
    if preview.scope_fingerprint != scope_fingerprint:
        await db_session.rollback()
        raise _preprod_scope_conflict(
            "preprod_cleanup_scope_changed",
            "The preprod cleanup scope changed after preview. Review a fresh preview before cleanup.",
        )

    markers = [run.marker for run in runs]
    user_ids: set[str] = set()
    tournament_ids: set[str] = set()
    for run in runs:
        user_ids.update(preprod_run_user_ids(run))
        tournament_ids.update(preprod_run_tournament_ids(run))

    try:
        await purge_deleted_media_metadata(
            db_session,
            owner_user_ids=user_ids,
            tournament_ids=tournament_ids,
        )
    except MediaCleanupRequired as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "media_cleanup_required",
                "message": "Дождитесь безопасного удаления медиа перед очисткой тестовых данных.",
                "statuses": exc.status_counts,
            },
        ) from exc

    subject_ids = set(user_ids) | set(tournament_ids)
    audit_logs_deleted = 0
    for user_chunk in preprod_cleanup_chunks(user_ids):
        audit_result = await db_session.execute(
            delete(AuditLog).where(AuditLog.actor_user_id.in_(user_chunk))
        )
        audit_logs_deleted += int(audit_result.rowcount or 0)
    for subject_chunk in preprod_cleanup_chunks(subject_ids):
        audit_result = await db_session.execute(
            delete(AuditLog).where(AuditLog.subject_id.in_(subject_chunk))
        )
        audit_logs_deleted += int(audit_result.rowcount or 0)

    tournaments_deleted = await delete_by_ids(db_session, Tournament, tournament_ids) if tournament_ids else 0
    users_deleted = await delete_by_ids(db_session, User, user_ids) if user_ids else 0

    remaining_users = await count_existing_ids(db_session, User, user_ids) if user_ids else 0
    remaining_tournaments = await count_existing_ids(db_session, Tournament, tournament_ids) if tournament_ids else 0
    ok = remaining_users == 0 and remaining_tournaments == 0
    cleanup_state = {
        "ok": ok,
        "cleaned_at": auth_session.now.isoformat(),
        "cleaned_by_user_id": auth_session.user.id,
        "note": note,
        "tournaments_deleted": tournaments_deleted,
        "users_deleted": users_deleted,
        "audit_logs_deleted": audit_logs_deleted,
        "remaining_users": remaining_users,
        "remaining_tournaments": remaining_tournaments,
    }
    for run in runs:
        run.cleanup_state = cleanup_state
        if ok:
            run.status = "cleaned"

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="admin.preprod_test_data.cleanup",
        subject_type="preprod_test_runs",
        subject_id=None,
        payload={
            "markers": markers,
            "note": note,
            "tournaments_deleted": tournaments_deleted,
            "users_deleted": users_deleted,
            "audit_logs_deleted": audit_logs_deleted,
            "remaining_users": remaining_users,
            "remaining_tournaments": remaining_tournaments,
        },
    )
    await db_session.commit()
    return AdminPreprodCleanupResponse(
        ok=ok,
        runs_updated=len(runs),
        tournaments_deleted=tournaments_deleted,
        users_deleted=users_deleted,
        audit_logs_deleted=audit_logs_deleted,
        markers=markers,
        remaining_users=remaining_users,
        remaining_tournaments=remaining_tournaments,
    )


@router.post("/preprod-test-runs/cleanup", response_model=AdminPreprodCleanupResponse)
async def admin_cleanup_all_preprod_test_data(
    payload: AdminPreprodCleanupRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminPreprodCleanupResponse:
    ensure_superadmin_role(auth_session)
    if payload.confirm != "DELETE_ALL_PREPROD_TEST_DATA":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "cleanup_confirmation_mismatch", "scope": "all"},
        )
    # Freeze run creation/status updates while the global scope is resolved and
    # revalidated so a new or changing run cannot slip past the preview token.
    await db_session.execute(
        text("LOCK TABLE platform.preprod_test_runs IN SHARE ROW EXCLUSIVE MODE")
    )
    runs = await _load_preprod_cleanup_runs(
        db_session,
        scope="all",
        marker=None,
        lock=True,
    )
    return await cleanup_preprod_runs(
        db_session,
        scope="all",
        marker=None,
        runs=runs,
        auth_session=auth_session,
        note=payload.note.strip(),
        scope_fingerprint=payload.scope_fingerprint,
    )


@router.post("/preprod-test-runs/{marker}/cleanup", response_model=AdminPreprodCleanupResponse)
async def admin_cleanup_preprod_test_run(
    marker: str,
    payload: AdminPreprodCleanupRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminPreprodCleanupResponse:
    ensure_superadmin_role(auth_session)
    if payload.confirm != "DELETE_TEST_DATA":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "cleanup_confirmation_mismatch", "scope": "marker"},
        )
    runs = await _load_preprod_cleanup_runs(
        db_session,
        scope="marker",
        marker=marker,
        lock=True,
    )
    return await cleanup_preprod_runs(
        db_session,
        scope="marker",
        marker=marker,
        runs=runs,
        auth_session=auth_session,
        note=payload.note.strip(),
        scope_fingerprint=payload.scope_fingerprint,
    )


@router.get("/tournaments", response_model=list[AdminTournamentResponse])
async def admin_list_tournaments(
    response: Response,
    search: str | None = Query(default=None, max_length=120),
    status_filter: str | None = Query(
        default=None,
        alias="status",
        pattern="^(registration_open|registration_closed|in_progress|completed|cancelled)$",
    ),
    visibility_filter: str | None = Query(
        default=None,
        alias="visibility",
        pattern="^(public|invite_only)$",
    ),
    attention: bool = Query(default=False),
    limit: int = Query(
        default=TOURNAMENT_LIST_DEFAULT_LIMIT,
        ge=1,
        le=TOURNAMENT_LIST_MAX_LIMIT,
    ),
    offset: int = Query(default=0, ge=0),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[AdminTournamentResponse]:
    ensure_admin_role(auth_session)

    filters = []
    normalized_search = (search or "").strip()
    if normalized_search:
        search_pattern = f"%{normalized_search}%"
        filters.append(
            or_(
                Tournament.name.ilike(search_pattern),
                Tournament.slug.ilike(search_pattern),
                User.display_name.ilike(search_pattern),
            )
        )
    if status_filter:
        filters.append(Tournament.status == status_filter)
    if visibility_filter:
        filters.append(Tournament.visibility == visibility_filter)
    if attention:
        filters.append(admin_tournament_attention_filter())

    total = int(
        await db_session.scalar(
            select(func.count())
            .select_from(Tournament)
            .join(User, User.id == Tournament.organizer_user_id)
            .where(*filters)
        )
        or 0
    )
    page_order = [Tournament.created_at.desc(), Tournament.id.desc()]
    if attention:
        page_order.insert(
            0,
            case(
                (admin_tournament_critical_attention_predicate(), 1),
                else_=0,
            ).desc(),
        )
    tournament_page = (
        select(
            Tournament.id.label("id"),
            Tournament.created_at.label("created_at"),
        )
        .join(User, User.id == Tournament.organizer_user_id)
        .where(*filters)
        .order_by(*page_order)
        .limit(limit)
        .offset(offset)
        .cte("tournament_page")
    )
    result_order = [tournament_page.c.created_at.desc(), tournament_page.c.id.desc()]
    if attention:
        result_order.insert(
            0,
            case(
                (admin_tournament_critical_attention_predicate(), 1),
                else_=0,
            ).desc(),
        )
    rows = (
        await db_session.execute(
            admin_tournament_with_counts_stmt(tournament_page).order_by(*result_order)
        )
    ).all()
    serialized = [
        serialize_tournament(
            tournament,
            organizer_display_name,
            int(participant_count),
            has_locked_deadlock_roster=bool(int(locked_roster_count)),
            match_count=int(match_count),
            latest_round_number=int(latest_round_number) if latest_round_number is not None else None,
            completed_match_count=int(completed_match_count),
            cancelled_match_count=int(cancelled_match_count),
            unfinished_match_count=int(unfinished_match_count),
        )
        for (
            tournament,
            organizer_display_name,
            participant_count,
            locked_roster_count,
            match_count,
            latest_round_number,
            completed_match_count,
            cancelled_match_count,
            unfinished_match_count,
        ) in rows
    ]
    set_pagination_headers(
        response,
        total=total,
        limit=limit,
        offset=offset,
        returned=len(serialized),
    )
    return serialized


@router.get("/tournaments/{slug}", response_model=AdminTournamentResponse)
async def admin_get_tournament(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentResponse:
    ensure_admin_role(auth_session)
    row = (
        await db_session.execute(
            admin_tournament_with_counts_stmt().where(Tournament.slug == slug)
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tournament not found.",
        )
    (
        tournament,
        organizer_display_name,
        participant_count,
        locked_roster_count,
        match_count,
        latest_round_number,
        completed_match_count,
        cancelled_match_count,
        unfinished_match_count,
    ) = row
    return serialize_tournament(
        tournament,
        organizer_display_name,
        int(participant_count),
        has_locked_deadlock_roster=bool(int(locked_roster_count)),
        match_count=int(match_count),
        latest_round_number=(
            int(latest_round_number) if latest_round_number is not None else None
        ),
        completed_match_count=int(completed_match_count),
        cancelled_match_count=int(cancelled_match_count),
        unfinished_match_count=int(unfinished_match_count),
    )


async def _admin_roster_response(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    role_slugs: list[str],
) -> AdminRosterResponse:
    snapshot = await load_admin_roster_snapshot(
        db_session,
        tournament=tournament,
        role_slugs=role_slugs,
    )
    return AdminRosterResponse.model_validate(public_roster_snapshot(snapshot))


async def _admin_roster_mutation(
    request: Request,
    *,
    slug: str,
    payload,
    operation: str,
    auth_session,
    db_session: AsyncSession,
) -> AdminRosterResponse:
    ensure_admin_role(auth_session)

    tournament = await db_session.scalar(
        select(Tournament).where(Tournament.slug == slug)
    )
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    payload_data = payload.model_dump(mode="json")
    reservation = await reserve_mutation_idempotency(
        db_session,
        actor_user_id=auth_session.user.id,
        scope=f"admin.tournament.roster:{tournament.id}:{operation}",
        key=request_idempotency_key(request),
        request_fingerprint=mutation_payload_fingerprint(
            {
                "tournament_id": tournament.id,
                "operation": operation,
                "payload": payload_data,
            }
        ),
    )
    if reservation is not None and reservation.replay:
        if reservation.record.resource_id != tournament.id:
            await db_session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The idempotency reservation has no matching tournament resource.",
            )
        return await _admin_roster_response(
            db_session,
            tournament=tournament,
            role_slugs=list(auth_session.role_slugs),
        )

    try:
        await mutate_admin_roster(
            db_session,
            tournament_id=tournament.id,
            actor_user_id=auth_session.user.id,
            role_slugs=auth_session.role_slugs,
            operation=operation,
            command=payload.model_dump(
                exclude={"expected_state_version", "reason", "override"}
            ),
            expected_state_version=payload.expected_state_version,
            reason=payload.reason.strip(),
            override=payload.override,
            now=auth_session.now,
        )
        bind_mutation_idempotency_resource(reservation, tournament.id)
        await db_session.commit()
    except AdminRosterError as exc:
        await db_session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except IntegrityError as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The roster changed concurrently or violates a roster invariant.",
        ) from exc

    invalidate_tournament_runtime_caches(tournament.id)
    await refresh_tournament_read_models(
        tournament.id,
        ("teams", "workspace_detail", "bracket_summary", "bracket_full"),
    )
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    return await _admin_roster_response(
        db_session,
        tournament=tournament,
        role_slugs=list(auth_session.role_slugs),
    )


@router.get("/tournaments/{slug}/roster", response_model=AdminRosterResponse)
async def admin_get_tournament_roster(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminRosterResponse:
    ensure_admin_role(auth_session)
    tournament = await db_session.scalar(
        select(Tournament).where(Tournament.slug == slug)
    )
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    return await _admin_roster_response(
        db_session,
        tournament=tournament,
        role_slugs=list(auth_session.role_slugs),
    )


@router.post("/tournaments/{slug}/roster/add-player", response_model=AdminRosterResponse)
async def admin_add_tournament_roster_player(
    request: Request,
    slug: str,
    payload: AdminRosterAddPlayerRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminRosterResponse:
    return await _admin_roster_mutation(
        request,
        slug=slug,
        payload=payload,
        operation="player_added",
        auth_session=auth_session,
        db_session=db_session,
    )


@router.post("/tournaments/{slug}/roster/remove-player", response_model=AdminRosterResponse)
async def admin_remove_tournament_roster_player(
    request: Request,
    slug: str,
    payload: AdminRosterRemovePlayerRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminRosterResponse:
    return await _admin_roster_mutation(
        request,
        slug=slug,
        payload=payload,
        operation="player_removed",
        auth_session=auth_session,
        db_session=db_session,
    )


@router.post("/tournaments/{slug}/roster/move-player", response_model=AdminRosterResponse)
async def admin_move_tournament_roster_player(
    request: Request,
    slug: str,
    payload: AdminRosterMovePlayerRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminRosterResponse:
    return await _admin_roster_mutation(
        request,
        slug=slug,
        payload=payload,
        operation="player_moved",
        auth_session=auth_session,
        db_session=db_session,
    )


@router.post("/tournaments/{slug}/roster/replace-player", response_model=AdminRosterResponse)
async def admin_replace_tournament_roster_player(
    request: Request,
    slug: str,
    payload: AdminRosterReplacePlayerRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminRosterResponse:
    return await _admin_roster_mutation(
        request,
        slug=slug,
        payload=payload,
        operation="player_replaced",
        auth_session=auth_session,
        db_session=db_session,
    )


@router.post("/tournaments/{slug}/roster/change-captain", response_model=AdminRosterResponse)
async def admin_change_tournament_roster_captain(
    request: Request,
    slug: str,
    payload: AdminRosterChangeCaptainRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminRosterResponse:
    return await _admin_roster_mutation(
        request,
        slug=slug,
        payload=payload,
        operation="captain_changed",
        auth_session=auth_session,
        db_session=db_session,
    )


@router.delete("/tournaments/{slug}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete_tournament(
    slug: str,
    payload: AdminTournamentDeleteRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    ensure_admin_role(auth_session)

    tournament = await db_session.scalar(
        select(Tournament)
        .where(Tournament.slug == slug)
        .with_for_update()
    )
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    if tournament.admin_test_fixture:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Удалите тестовый турнир через раздел ручного тестирования.",
        )
    if payload.confirmation_name.strip() != tournament.name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Введите точное название турнира для подтверждения удаления.",
        )

    tournament_id = tournament.id
    tournament_name = tournament.name
    tournament_slug = tournament.slug
    organizer_user_id = tournament.organizer_user_id
    cover_key = object_key_from_upload_url(tournament.cover_url)
    try:
        media_metadata_deleted = await purge_deleted_media_metadata(
            db_session,
            tournament_ids=(tournament_id,),
        )
    except MediaCleanupRequired as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "tournament_media_cleanup_required",
                "message": (
                    "Сначала удалите баннер турнира и дождитесь завершения "
                    "безопасной очистки медиа."
                ),
                "statuses": exc.status_counts,
            },
        ) from exc
    assignment_result = await db_session.execute(
        delete(TournamentDeadlockAssignmentRun).where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id
        )
    )
    captain_result = await db_session.execute(
        delete(TournamentDeadlockCaptainRound).where(
            TournamentDeadlockCaptainRound.tournament_id == tournament_id
        )
    )
    ready_result = await db_session.execute(
        delete(TournamentDeadlockReadyRound).where(
            TournamentDeadlockReadyRound.tournament_id == tournament_id
        )
    )
    tournament_result = await db_session.execute(
        delete(Tournament).where(Tournament.id == tournament_id)
    )
    if int(tournament_result.rowcount or 0) != 1:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Не удалось удалить турнир из-за конкурентного изменения.",
        )

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="admin.tournament.delete",
        subject_type="tournament",
        subject_id=tournament_id,
        payload={
            "name": tournament_name,
            "slug": tournament_slug,
            "visibility": tournament.visibility,
            "status": tournament.status,
            "organizer_user_id": tournament.organizer_user_id,
            "assignment_runs_deleted": int(assignment_result.rowcount or 0),
            "captain_rounds_deleted": int(captain_result.rowcount or 0),
            "ready_rounds_deleted": int(ready_result.rowcount or 0),
            "media_metadata_deleted": media_metadata_deleted,
            "note": payload.note.strip(),
        },
    )
    await db_session.commit()

    await delete_user_account_read_model(organizer_user_id)
    await delete_tournament_read_models(
        tournament_id,
        ("teams", "workspace_detail", "bracket_summary", "bracket_full"),
    )
    await delete_tournament_profile_access_state(tournament_slug)

    from apps.platform_api.app.services.tournament_runtime_cache import (
        invalidate_tournament_runtime_caches,
    )

    invalidate_tournament_runtime_caches(tournament_id)
    if cover_key is not None:
        await run_in_threadpool(get_object_storage().delete, cover_key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/users", response_model=list[AdminUserResponse])
async def admin_list_users(
    response: Response,
    search: str | None = Query(default=None, max_length=120),
    status_filter: str | None = Query(default=None, alias="status", max_length=20),
    role: str | None = Query(default=None, max_length=64),
    tournament_banned: bool | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[AdminUserResponse]:
    ensure_admin_role(auth_session)

    filters = []
    normalized_search = (search or "").strip()
    if normalized_search:
        search_pattern = f"%{normalized_search}%"
        filters.append(
            or_(
                User.id.ilike(search_pattern),
                User.email.ilike(search_pattern),
                User.display_name.ilike(search_pattern),
            )
        )
    if status_filter:
        filters.append(User.status == status_filter.strip())
    normalized_role = (role or "").strip()
    if normalized_role:
        filters.append(
            exists(
                select(1)
                .select_from(UserRole)
                .join(Role, Role.id == UserRole.role_id)
                .where(
                    UserRole.user_id == User.id,
                    Role.slug == normalized_role,
                )
            )
        )
    if tournament_banned is not None:
        filters.append(
            User.tournament_banned_at.is_not(None)
            if tournament_banned
            else User.tournament_banned_at.is_(None)
        )

    total = int(
        await db_session.scalar(
            select(func.count()).select_from(User).where(*filters)
        )
        or 0
    )
    stmt = (
        select(User)
        .where(*filters)
        .order_by(User.created_at.desc(), User.id.desc())
        .limit(limit)
        .offset(offset)
    )

    users = list((await db_session.scalars(stmt)).all())
    roles_by_user = await role_slugs_for_users(db_session, [user.id for user in users])
    serialized = [
        serialize_user(
            user,
            roles_by_user.get(user.id, []),
            actor_role_slugs=list(auth_session.role_slugs),
        )
        for user in users
    ]
    set_pagination_headers(
        response,
        total=total,
        limit=limit,
        offset=offset,
        returned=len(serialized),
    )
    return serialized


@router.get("/users/{user_id}", response_model=AdminUserResponse)
async def admin_get_user(
    user_id: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    ensure_admin_role(auth_session)

    user = await db_session.scalar(select(User).where(User.id == user_id))
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    roles_by_user = await role_slugs_for_users(db_session, [user.id])
    return serialize_user(
        user,
        roles_by_user.get(user.id, []),
        actor_role_slugs=list(auth_session.role_slugs),
    )


@router.patch("/users/{user_id}/tournament-credits", response_model=AdminUserResponse)
async def admin_update_tournament_credits(
    user_id: str,
    payload: AdminUserTournamentCreditsUpdateRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    ensure_admin_role(auth_session)

    user = await db_session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    previous_public_credits = int(user.public_tournament_credits or 0)
    previous_private_credits = int(user.private_tournament_credits or 0)
    user.public_tournament_credits = payload.public_tournament_credits
    user.private_tournament_credits = payload.private_tournament_credits
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="admin.user.tournament_credits",
        subject_type="user",
        subject_id=user.id,
        payload={
            "previous_public_tournament_credits": previous_public_credits,
            "public_tournament_credits": user.public_tournament_credits,
            "previous_private_tournament_credits": previous_private_credits,
            "private_tournament_credits": user.private_tournament_credits,
            "note": payload.note.strip(),
        },
    )
    await db_session.commit()
    invalidate_user_session_cache(user.id)
    await delete_user_account_read_model(user.id)
    await db_session.refresh(user)
    roles_by_user = await role_slugs_for_users(db_session, [user.id])
    return serialize_user(
        user,
        roles_by_user.get(user.id, []),
        actor_role_slugs=list(auth_session.role_slugs),
    )


@router.patch("/users/{user_id}/admin-role", response_model=AdminUserResponse)
async def admin_update_admin_role(
    user_id: str,
    payload: AdminUserRoleUpdateRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminUserResponse:
    ensure_superadmin_role(auth_session)

    user = await db_session.scalar(
        select(User).where(User.id == user_id).with_for_update()
    )
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    admin_role = await db_session.scalar(select(Role).where(Role.slug == "admin"))
    if admin_role is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Admin role is missing.")

    existing = await db_session.scalar(
        select(UserRole).where(
            UserRole.user_id == user.id,
            UserRole.role_id == admin_role.id,
        )
    )
    was_admin = existing is not None
    if payload.is_admin and existing is None:
        db_session.add(UserRole(user_id=user.id, role_id=admin_role.id))
    elif not payload.is_admin and existing is not None:
        await db_session.execute(
            delete(UserRole).where(
                UserRole.user_id == user.id,
                UserRole.role_id == admin_role.id,
            )
        )
    if was_admin == payload.is_admin:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Admin role did not change.")

    invalidated_sessions = await invalidate_user_sessions(
        db_session,
        user_id=user.id,
        now=auth_session.now,
    )

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="admin.user.admin_role",
        subject_type="user",
        subject_id=user.id,
        payload={
            "previous_is_admin": was_admin,
            "is_admin": payload.is_admin,
            "sessions_invalidated": invalidated_sessions,
            "note": payload.note.strip(),
        },
    )
    await db_session.commit()
    invalidate_user_session_cache(user.id)
    await delete_user_account_read_model(user.id)
    roles_by_user = await role_slugs_for_users(db_session, [user.id])
    return serialize_user(
        user,
        roles_by_user.get(user.id, []),
        actor_role_slugs=list(auth_session.role_slugs),
    )


@router.patch("/tournaments/{slug}", response_model=AdminTournamentResponse)
async def admin_override_tournament(
    slug: str,
    payload: AdminTournamentOverrideRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> AdminTournamentResponse:
    ensure_admin_role(auth_session)

    tournament = await db_session.scalar(
        select(Tournament).where(Tournament.slug == slug).with_for_update()
    )
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    original_status = tournament.status
    original_visibility = tournament.visibility
    original_schedule = (
        tournament.registration_starts_at,
        tournament.registration_closes_at,
        tournament.ready_check_starts_at,
        tournament.ready_check_ends_at,
        tournament.captain_selection_starts_at,
        tournament.starts_at,
        tournament.ends_on,
    )
    active_ready_round = await db_session.scalar(
        select(TournamentDeadlockReadyRound)
        .where(
            TournamentDeadlockReadyRound.tournament_id == tournament.id,
            TournamentDeadlockReadyRound.status == "active",
        )
        .with_for_update()
    )
    note = (payload.note or "").strip() or None

    if payload.status is None and payload.visibility is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide status or visibility to apply an override.",
        )
    if note is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide an audit note before applying an admin override.",
        )

    if payload.status is not None:
        if payload.status == "registration_open":
            locked_roster_count = await db_session.scalar(
                select(func.count())
                .select_from(TournamentDeadlockAssignmentRun)
                .where(
                    TournamentDeadlockAssignmentRun.tournament_id == tournament.id,
                    TournamentDeadlockAssignmentRun.status == "locked",
                )
            )
            if int(locked_roster_count or 0) > 0:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Registration cannot be opened while the Deadlock roster is locked.",
                )
            schedule_values = (
                payload.registration_closes_at,
                payload.ready_check_starts_at,
                payload.ready_check_ends_at,
                payload.captain_selection_starts_at,
                payload.starts_at,
            )
            if any(value is None or value <= auth_session.now for value in schedule_values):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="All new workflow dates must be in the future.",
                )
            try:
                new_end = payload.rescheduled_end(tournament.starts_at, tournament.ends_on)
                await ensure_commitment_dates_available(
                    db_session,
                    tournament=tournament,
                    starts_at=payload.starts_at,
                    ends_on=new_end,
                )
            except OverflowError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Rescheduled end date is out of range.",
                ) from exc
            except PlayerCommitmentConflict as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The new dates overlap another active team commitment.",
                ) from exc
            await supersede_published_deadlock_assignment_run_for_tournament(
                db_session,
                tournament_id=tournament.id,
            )
            tournament.registration_starts_at = auth_session.now
            tournament.registration_closes_at = payload.registration_closes_at
            tournament.ready_check_starts_at = payload.ready_check_starts_at
            tournament.ready_check_ends_at = payload.ready_check_ends_at
            tournament.captain_selection_starts_at = payload.captain_selection_starts_at
            tournament.starts_at = payload.starts_at
            tournament.ends_on = new_end
            # The exclusion constraint also covers cascaded date changes.
            # Check it here before later reads can trigger an implicit flush.
            try:
                await db_session.flush()
            except IntegrityError as exc:
                if not is_commitment_conflict(exc):
                    raise
                await db_session.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The new dates overlap another active team commitment.",
                ) from exc
            tournament.automation_ready_check_started_at = None
            tournament.automation_ready_check_closed_at = None
            tournament.automation_captain_round_started_at = None
            tournament.automation_captain_round_finalized_at = None
            tournament.automation_assignment_generated_at = None
            tournament.automation_last_error = None
            tournament.automation_failure_count = 0
            tournament.automation_retry_after = None
        elif payload.status == "registration_closed":
            tournament.registration_closes_at = auth_session.now
        tournament.status = payload.status
    if payload.visibility is not None:
        if payload.visibility == "public" and original_visibility != "public":
            normalized_name = await lock_tournament_name(db_session, name=tournament.name)
            if await public_tournament_name_exists(
                db_session,
                normalized_name=normalized_name,
                exclude_tournament_id=tournament.id,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Турнир с таким публичным названием уже существует.",
                )
        tournament.visibility = payload.visibility

    schedule_changed = original_schedule != (
        tournament.registration_starts_at,
        tournament.registration_closes_at,
        tournament.ready_check_starts_at,
        tournament.ready_check_ends_at,
        tournament.captain_selection_starts_at,
        tournament.starts_at,
        tournament.ends_on,
    )
    ready_check_schedule_changed = original_schedule[2:4] != (
        tournament.ready_check_starts_at,
        tournament.ready_check_ends_at,
    )
    ready_round_closed_by_override = active_ready_round is not None and (
        tournament.status in {"completed", "cancelled"}
        or ready_check_schedule_changed
    )
    if ready_round_closed_by_override:
        active_ready_round.status = "closed"
        active_ready_round.closed_at = active_ready_round.closed_at or auth_session.now
        await freeze_ready_profiles(db_session, tournament=tournament, ready_round=active_ready_round)
        if tournament.status in {"completed", "cancelled"}:
            mark_ready_check_closed(tournament, now=auth_session.now)
    if (
        tournament.status == original_status
        and tournament.visibility == original_visibility
        and not schedule_changed
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Override did not change tournament state.",
        )

    released_commitments = 0
    reactivated_commitments = 0
    if tournament.status in {"completed", "cancelled"}:
        released_commitments = await release_active_commitments(
            db_session,
            tournament_id=tournament.id,
            released_at=auth_session.now,
            release_reason=(
                "admin_tournament_completed"
                if tournament.status == "completed"
                else "admin_tournament_cancelled"
            ),
        )
    elif original_status in {"completed", "cancelled"} and tournament.status != original_status:
        try:
            reactivated_commitments = await reactivate_viable_tournament_commitments(
                db_session,
                tournament_id=tournament.id,
                activated_at=auth_session.now,
            )
        except (PlayerCommitmentConflict, IntegrityError) as exc:
            if isinstance(exc, IntegrityError) and not is_commitment_conflict(exc):
                raise
            await db_session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The tournament cannot be reopened because of an overlapping team commitment.",
            ) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="admin.tournament.override",
        subject_type="tournament",
        subject_id=tournament.id,
        payload={
            "tournament_slug": tournament.slug,
            "from_status": original_status,
            "to_status": tournament.status,
            "from_visibility": original_visibility,
            "to_visibility": tournament.visibility,
            "registration_starts_at": tournament.registration_starts_at.isoformat()
            if tournament.registration_starts_at
            else None,
            "registration_closes_at": tournament.registration_closes_at.isoformat()
            if tournament.registration_closes_at
            else None,
            "ready_check_starts_at": tournament.ready_check_starts_at.isoformat()
            if tournament.ready_check_starts_at
            else None,
            "ready_check_ends_at": tournament.ready_check_ends_at.isoformat()
            if tournament.ready_check_ends_at
            else None,
            "captain_selection_starts_at": tournament.captain_selection_starts_at.isoformat()
            if tournament.captain_selection_starts_at
            else None,
            "starts_at": tournament.starts_at.isoformat() if tournament.starts_at else None,
            "ends_on": tournament.ends_on.isoformat() if tournament.ends_on else None,
            "released_commitments": released_commitments,
            "reactivated_commitments": reactivated_commitments,
            "note": note,
        },
    )
    try:
        await db_session.commit()
    except IntegrityError as exc:
        await db_session.rollback()
        if is_commitment_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The tournament dates overlap another active team commitment.",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Турнир с таким публичным названием уже существует.",
        ) from exc
    if original_visibility != tournament.visibility:
        await delete_user_account_read_model(tournament.organizer_user_id)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    await db_session.refresh(tournament)
    if ready_round_closed_by_override and active_ready_round is not None:
        await db_session.refresh(active_ready_round)

    row = (
        await db_session.execute(
            admin_tournament_with_counts_stmt().where(Tournament.id == tournament.id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    (
        tournament,
        organizer_display_name,
        participant_count,
        locked_roster_count,
        match_count,
        latest_round_number,
        completed_match_count,
        cancelled_match_count,
        unfinished_match_count,
    ) = row
    return serialize_tournament(
        tournament,
        organizer_display_name or "Unknown",
        int(participant_count),
        has_locked_deadlock_roster=bool(int(locked_roster_count)),
        match_count=int(match_count),
        latest_round_number=int(latest_round_number) if latest_round_number is not None else None,
        completed_match_count=int(completed_match_count),
        cancelled_match_count=int(cancelled_match_count),
        unfinished_match_count=int(unfinished_match_count),
    )
