from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields
from hashlib import sha256
import logging
import secrets
import string
import time
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Iterable, Literal, Sequence, TypeVar

from fastapi import APIRouter, Depends, File, HTTPException, Path, Query, Request, Response, UploadFile, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import (
    Select,
    String,
    and_,
    bindparam,
    case,
    delete,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
    union,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from apps.platform_api.app.api.pagination import (
    CursorDecodeError,
    PARTICIPANT_LIST_DEFAULT_LIMIT,
    PARTICIPANT_LIST_MAX_LIMIT,
    TOURNAMENT_LIST_DEFAULT_LIMIT,
    TOURNAMENT_LIST_MAX_LIMIT,
    decode_cursor,
    encode_cursor,
    set_cursor_pagination_headers,
    set_pagination_headers,
)
from apps.platform_api.app.api.schemas import (
    TournamentDeadlockAutoAssignmentRunResponse,
    TournamentDeadlockAutoAssignmentJobResponse,
    TournamentDeadlockAutoAssignmentStateResponse,
    TournamentDeadlockCaptainEntryResponse,
    TournamentDeadlockCaptainPreviewResponse,
    TournamentDeadlockCaptainRoundResponse,
    TournamentDeadlockCaptainRoundStartRequest,
    TournamentDeadlockCaptainRoundStateResponse,
    TournamentDeadlockCaptainRoundRespondRequest,
    TournamentDeadlockReadyCheckStateResponse,
    TournamentDeadlockReadyRoundResponse,
    TournamentDeadlockReadyVoteRequest,
    TournamentDeadlockReadyVoteResponse,
    DeadlockProfileResponse,
    MediaAcceptedResponse,
    MediaDeleteAcceptedResponse,
    MediaDescriptorResponse,
    TournamentCreateRequest,
    TournamentCardResponse,
    TournamentInviteClaimRequest,
    TournamentInviteCodeAvailabilityResponse,
    TournamentInviteCreateRequest,
    TournamentInviteRedeemResponse,
    TournamentInviteResponse,
    TournamentBracketMatchResponse,
    TournamentBracketCapabilitiesResponse,
    TournamentBracketResponse,
    TournamentBracketTeamMemberResponse,
    TournamentBracketTeamResponse,
    TournamentMatchCreateRequest,
    TournamentMatchReportRequest,
    TournamentMatchResponse,
    TournamentMatchScheduleUpdateRequest,
    TournamentMatchStatusUpdateRequest,
    TournamentRoundScheduleUpdateRequest,
    TournamentParticipantJoinRequest,
    TournamentParticipantManageRequest,
    TournamentParticipantModerationRequest,
    TournamentParticipantResponse,
    PlayerTournamentCommitmentResponse,
    TournamentResponse,
    TournamentScopedProfileResponse,
    TournamentStatusUpdateRequest,
    TournamentRegistrationPreview,
    TournamentWorkspaceResponse,
)
from apps.platform_api.app.services.current_user import serialize_current_user
from apps.platform_api.app.services.user_account_read_models import (
    delete_user_account_read_model,
)
from apps.platform_api.app.services.tournament_participant_policy import (
    enforce_tournament_participant_policy,
)
from apps.platform_api.app.services.tournament_participation_ban import (
    PARTICIPATION_USER_LOCK,
    TournamentParticipationBanned,
    ensure_user_can_participate,
    lock_user_for_participation,
    user_is_tournament_banned,
)
from apps.platform_api.app.services.tournament_workspace_access import (
    ACTIVE_PARTICIPANT_STATUSES,
    enforce_tournament_bearer_read_rate_limit,
    ensure_workspace_private_membership,
    ensure_private_tournament_read_membership_is_active,
    get_tournament_profile_session,
    private_tournament_read_membership_is_active,
    strict_invite_code_query,
)
from apps.platform_api.app.services.tournament_write_serialization import (
    serialize_tournament_write_invariants,
)
from apps.platform_api.app.services.media import (
    accepted_media_response,
    api_media_service,
    compatibility_media_url,
    enqueue_media_asset,
    load_media_descriptors,
    raise_media_http_error,
    upload_file_chunks,
    upload_size_hint,
)
from apps.platform_api.app.services.bracket_projection import (
    BracketRosterMember,
    BracketRosterTeam,
    BracketSummaryMatch,
    BracketSummaryTeam,
    final_round_number,
    load_bracket_roster_rows,
    load_bracket_summary_rows,
    load_bracket_team_rows,
)
from apps.platform_api.app.services.bracket_transport import (
    SummaryEncoding,
    encoded_bracket_summary,
    summary_encoding,
)
from apps.platform_api.app.services.brackets import (
    advance_revision,
    create_full_bracket_graph,
    ensure_expected_revision,
    lock_tournament_for_bracket,
    schedule_round,
    validate_schedule_change,
)
from apps.platform_api.app.services.deadlock_ready_profiles import (
    freeze_ready_profiles,
    load_ready_profile_snapshot,
)
from apps.platform_api.app.services.match_reports import apply_match_report, reopen_match
from apps.platform_api.app.services.roster_lock_admission import admit_roster_lock
from apps.platform_api.app.services.player_commitments import (
    PlayerCommitmentConflict,
    commitment_overlaps,
    is_commitment_conflict,
    release_active_commitments,
)
from apps.platform_api.app.services.mutation_idempotency import (
    bind_mutation_idempotency_resource,
    mutation_payload_fingerprint,
    request_idempotency_key,
    reserve_mutation_idempotency,
)
from apps.platform_api.app.services.tournament_allowances import (
    PRIVATE_TOURNAMENT_MONTHLY_LIMIT,
    private_tournament_monthly_remaining,
)
from apps.platform_api.app.services.tournament_workflow import (
    ReadyRoundStateSnapshot,
    TournamentCompletionError,
    TournamentStatusTransitionError,
    build_deadlock_ready_round_state_snapshot,
    deadlock_auto_assignment_run_freshness,
    deadlock_auto_assignment_state_runs_for_tournament,
    deadlock_auto_assignment_stale_detail,
    deadlock_captain_entries_for_round,
    deadlock_captain_round_for_tournament,
    deadlock_closed_ready_round_for_tournament,
    deadlock_latest_auto_assignment_inputs_for_tournament,
    deadlock_locked_auto_assignment_run_for_tournament,
    deadlock_published_auto_assignment_run_for_tournament,  # noqa: F401 - patchable compatibility hook
    supersede_published_deadlock_assignment_run_for_tournament,
    deadlock_ready_candidate_rows_for_round,
    deadlock_ready_check_read_preflight,
    deadlock_ready_round_for_tournament,
    deadlock_ready_state_response_for_tournament,
    deadlock_ready_state_round_for_tournament,
    finalize_locked_deadlock_assignment_with_commitments,
    lock_deadlock_assignment_run_for_tournament,
    lock_tournament_for_workflow,
    mark_ready_check_closed,
    mark_ready_check_started,
    prepare_deadlock_ready_vote,
    prepare_deadlock_captain_candidate_rows,
    prune_participant_from_active_captain_round,
    prune_participant_from_active_ready_round,
    participant_status_is_inactive,
    serialize_deadlock_ready_round,
    tournament_has_locked_deadlock_roster,
    transition_tournament_status,
    upsert_deadlock_ready_vote,
)
from apps.platform_api.app.services.tournament_runtime_cache import (
    register_tournament_runtime_cache_invalidator,
)
from apps.platform_api.app.services.tournament_catalog_cache import (
    PublicTournamentListCacheEntry,
    get_or_build_public_tournament_list,
    public_tournament_list_cache_key,
)
from apps.platform_api.app.services.tournament_catalog_read_models import (
    refresh_tournament_list_read_model_after_commit,
)
from apps.platform_api.app.services.tournament_read_models import (
    TournamentViewChanged,
    ensure_current_tournament_version,
    read_model_read_or_build,
    refresh_tournament_read_models,
)
from apps.platform_api.app.services.profile_read_models import (
    TournamentProfileCard,
    get_or_build_profile_read_model,
    profile_read_model_cached_revision,
    profile_read_model_key,
    profile_read_model_payload,
    resolve_cached_tournament_profile,
)
from apps.platform_api.app.services.tournament_profile_access import (
    add_joined_tournament_profile_viewer,
    decode_profile_access_state,
    refresh_tournament_profile_access_state,
    read_tournament_profile_pipeline,
)
from apps.platform_api.app.services.tournament_teams import (
    load_tournament_team_state,
    materialize_assignment_run_teams,
)
from apps.platform_api.app.services.tournament_versions import tournament_state_version
from apps.platform_api.app.services.tournament_participant_capacity import (
    PARTICIPANT_SLOT_MATERIALIZATION_LIMIT,
    claim_slot_for_existing_participant,
    has_free_participant_slot,
    insert_participant_with_capacity,
    release_participant_slot,
)
from python_packages.platform_domain.deadlock import (
    AutoAssignmentError,
    AutoAssignmentRunFreshness,
    AutoAssignmentRunWorkflowError,
    CaptainRoundState,
    DEFAULT_TEAM_COUNT_LIMIT,
    normalize_requested_teams_count,
    resolve_effective_teams_count,
    assign_captain_team_numbers,
    build_captain_preview,
    calculate_player_strength,
    captain_priority_bucket,
    transition_auto_assignment_run_status,
    prepare_ready_check_start,
    prepare_captain_round_entries,
)
from python_packages.platform_domain.tournaments import (
    ExistingBracketMatchState,
    SOLO_TOURNAMENT_FORMAT,
    TournamentWorkflowError,
    available_match_statuses,
    available_tournament_statuses,
    build_next_round_matches,
    can_view_tournament_summary,
    can_view_tournament_workspace,
    ensure_solo_entry,
    ensure_supported_tournament_format,
    ensure_tournament_rank_allows_join,
    ensure_organizer_can_moderate_participants,
    ensure_participant_restoration_allowed,
    ensure_match_team_ids_are_locked,
    can_self_join_tournament,
    can_self_leave_tournament,
    ensure_deadlock_match_staging_allowed,
    ensure_match_admin_actions_allowed,
    ensure_match_deletion_allowed,
    ensure_match_report_allowed,
    ensure_match_round_staging_allowed,
    ensure_deadlock_registration_changes_allowed,
    ensure_deadlock_roster_staging_allowed,
    ensure_organizer_can_manage_participants,
    invite_is_active,
    is_solo_tournament_format,
    format_final_round,
    match_format_for_round,
    normalize_tournament_allowed_ranks,
    normalize_strict_invite_code,
    remaining_invite_uses,
    resolve_match_report,
    strength_seed_teams,
    transition_participant_status,
    transition_match_status,
)
from python_packages.platform_infra.audit import write_audit_log
from python_packages.platform_infra.db import (
    checkout_db_connection,
    get_db_session,
    get_lazy_db_session,
    ready_vote_db_session,
    release_db_connection,
    session_factory,
)
from python_packages.platform_infra.invite_rate_limit import check_invite_rate_limit
from python_packages.platform_infra.media.errors import MediaError
from python_packages.platform_infra.media.source_store import StagedSource
from python_packages.platform_infra.media_rate_limit import check_media_upload_rate_limit
from python_packages.platform_infra.models import (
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
    TournamentInvite,
    TournamentListReadModel,
    TournamentMatch,
    TournamentParticipant,
    TournamentParticipantSlot,
    TournamentTeam,
    TournamentTeamMember,
    User,
)
from python_packages.platform_infra.security import (
    ReadyVoteAuthSnapshot,
    authenticate_ready_vote,
    get_authenticated_session,
    get_authenticated_session_for_tournament_read,
    get_optional_authenticated_session,
    load_tournament_read_session,
)
from python_packages.platform_infra.performance import (
    current_request_metrics,
    measure_workspace_stage,
    record_profile_read_model_event,
    record_ready_vote_span,
    record_tournament_profile_access_event,
)
from python_packages.platform_infra.ready_vote_admission import (
    READY_VOTE_ADMISSION_SEVERE,
    get_ready_vote_admission_controller,
)
from python_packages.platform_infra.tournament_names import (
    lock_tournament_name,
    public_tournament_name_exists,
)
from python_packages.platform_infra.slugs import unique_slug_from_name

class ReadyVoteFastPathRoute(APIRoute):
    """Keep FastAPI's contract while avoiding generic dependency solving.

    Ready Vote has no FastAPI dependencies: CSRF is enforced by middleware and
    authentication, eligibility, and transaction ownership are enforced by the
    endpoint itself.  The normal FastAPI request handler still walks the
    dependency graph and constructs a solved-values mapping for this simple
    two-argument operation.  This route keeps body validation and response
    filtering equivalent, but calls the already-bound endpoint directly.
    """

    async def _validated_payload(self, request: Request) -> TournamentDeadlockReadyVoteRequest:
        body = await request.body()
        if not body:
            try:
                return TournamentDeadlockReadyVoteRequest.model_validate(None)
            except ValidationError as exc:
                raise RequestValidationError(
                    _body_validation_errors(exc),
                    body=None,
                ) from exc

        content_type = request.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        try:
            if media_type == "application/json" or media_type.endswith("+json"):
                return TournamentDeadlockReadyVoteRequest.model_validate_json(body)
            return TournamentDeadlockReadyVoteRequest.model_validate(body)
        except ValidationError as exc:
            raise RequestValidationError(
                _body_validation_errors(exc),
                body=body,
            ) from exc

    def get_route_handler(self):
        endpoint = self.endpoint

        async def app(request: Request) -> Response:
            payload = await self._validated_payload(request)
            raw_response = await endpoint(
                slug=request.path_params["slug"],
                payload=payload,
                request=request,
            )
            if isinstance(raw_response, Response):
                return raw_response
            response = TournamentDeadlockReadyVoteResponse.model_validate(raw_response)
            return Response(
                content=response.model_dump_json(),
                media_type="application/json",
            )

        return app


def _body_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for error in exc.errors():
        normalized = dict(error)
        normalized["loc"] = ("body", *tuple(normalized.get("loc", ())))
        errors.append(normalized)
    return errors


router = APIRouter()
ready_vote_router = APIRouter(route_class=ReadyVoteFastPathRoute)

logger = logging.getLogger(__name__)

INVITE_CODE_ALPHABET = string.ascii_uppercase + string.digits
INACTIVE_PARTICIPANT_STATUSES = ("withdrawn", "disqualified")
DEFAULT_TOURNAMENT_COVER_URL = (
    "/assets/tournament-covers/tournament-cover-template-1-v1.webp"
)
PAGINATION_EXPOSE_HEADERS = "X-Limit, X-Has-More, X-Next-Cursor"
TOURNAMENT_CURSOR_VERSION = 1
READY_CHECK_STATE_CACHE_TTL_SECONDS = 30.0
READY_CHECK_STATE_CACHE_MAX_ENTRIES = 128
PARTICIPANT_PAGE_CACHE_TTL_SECONDS = 30.0
PARTICIPANT_PAGE_CACHE_MAX_ENTRIES = 512
PUBLIC_WORKSPACE_SNAPSHOT_CACHE_TTL_SECONDS = 2.0
PUBLIC_WORKSPACE_SNAPSHOT_CACHE_MAX_ENTRIES = 128
MANUAL_READY_CHECK_DURATION = timedelta(minutes=10)
TERMINAL_TOURNAMENT_STATUSES = frozenset(("completed", "cancelled"))
_ORGANIZER_AVATAR_ASSET_ID_UNSET = object()


def bracket_capabilities(
    *,
    tournament_status: str,
    can_manage: bool,
) -> TournamentBracketCapabilitiesResponse:
    """Return action capabilities independently from the structural bracket state."""

    can_manage_matches = bool(can_manage and tournament_status not in TERMINAL_TOURNAMENT_STATUSES)
    return TournamentBracketCapabilitiesResponse(
        can_manage=can_manage_matches,
        can_schedule_matches=can_manage_matches,
        can_report_matches=bool(
            can_manage_matches
            and tournament_status in {"registration_closed", "in_progress"}
        ),
    )


def _representation_etag(*parts: object) -> str:
    fingerprint = "bracket-v2|" + "|".join(str(part) for part in parts)
    return f'"{sha256(fingerprint.encode("utf-8")).hexdigest()}"'


def _conditional_headers(etag: str) -> dict[str, str]:
    return {
        "ETag": etag,
        "Cache-Control": "private, no-cache",
        "Vary": "Cookie, Accept-Encoding",
    }


def _serialized_model_response(payload: Any, *, etag: str) -> Response:
    return Response(
        content=payload.model_dump_json(),
        media_type="application/json",
        headers=_conditional_headers(etag),
    )


def _workspace_response_etag(
    workspace_response: TournamentWorkspaceResponse,
    *,
    workspace_view: str,
    participants_limit: int,
    participants_offset: int,
    include_current_user: bool,
    user_id: str,
) -> str:
    ready_check = workspace_response.ready_check
    ready_round_id = None
    ready_check_current_user_choice = None
    if ready_check is not None:
        active_round = ready_check.active_round or ready_check.latest_round
        ready_round_id = active_round.id if active_round is not None else None
        ready_check_current_user_choice = (
            active_round.current_user_choice if active_round is not None else None
        )
    return _workspace_etag_from_values(
        tournament_id=workspace_response.tournament.id,
        tournament_state_version=workspace_response.tournament.state_version,
        workspace_view=workspace_view,
        participants_limit=participants_limit,
        participants_offset=participants_offset,
        include_current_user=include_current_user,
        user_id=user_id,
        bracket_revision=(
            workspace_response.bracket.revision
            if workspace_response.bracket is not None
            else None
        ),
        ready_check_state_version=(
            ready_check.state_version if ready_check is not None else None
        ),
        ready_round_id=ready_round_id,
        ready_check_current_user_choice=ready_check_current_user_choice,
        active_commitment_id=(
            workspace_response.current_user_active_commitment.id
            if workspace_response.current_user_active_commitment else None
        ),
        current_user_team_id=workspace_response.tournament.current_user_team_id,
        current_user_is_substitute=workspace_response.tournament.current_user_is_substitute,
    )


def _workspace_etag_from_values(
    *,
    tournament_id: str,
    tournament_state_version: int,
    workspace_view: str,
    participants_limit: int,
    participants_offset: int,
    include_current_user: bool,
    user_id: str,
    bracket_revision: int | None,
    ready_check_state_version: int | None,
    ready_round_id: int | None,
    ready_check_current_user_choice: str | None = None,
    active_commitment_id: str | None = None,
    current_user_team_id: str | None = None,
    current_user_is_substitute: bool = False,
) -> str:
    return _representation_etag(
        "workspace",
        tournament_id,
        tournament_state_version,
        workspace_view,
        participants_limit,
        participants_offset,
        include_current_user,
        user_id,
        bracket_revision,
        ready_check_state_version,
        ready_round_id,
        ready_check_current_user_choice,
        active_commitment_id,
        current_user_team_id,
        current_user_is_substitute,
    )


def _etag_weak_value(value: str) -> str:
    normalized = value.strip()
    if normalized.startswith("W/"):
        return normalized[2:].strip()
    return normalized


def _conditional_response(
    request: Request,
    response: Response,
    *,
    etag: str,
) -> Response | None:
    response.headers.update(_conditional_headers(etag))
    return _not_modified(request, etag=etag)


def _not_modified(request: Request, *, etag: str) -> Response | None:
    """Compare a preflight ETag without attaching it to an unfinished body."""
    raw_header = request.headers.get("if-none-match", "")
    if raw_header.strip() == "*" or _etag_weak_value(etag) in {
        _etag_weak_value(item) for item in raw_header.split(",") if item.strip()
    }:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers=_conditional_headers(etag),
        )
    return None


def ready_check_state_version(
    active_round: TournamentDeadlockReadyRoundResponse | None,
    latest_round: TournamentDeadlockReadyRoundResponse | None,
) -> int:
    round_response = active_round or latest_round
    if round_response is None:
        return 0
    return (
        int(round_response.id) * 1_000_000
        + int(round_response.ready_count) * 1_000
        + int(round_response.declined_count)
    )


@dataclass(frozen=True, slots=True)
class ReadyCheckStateCacheEntry:
    expires_at: float
    active_round: ReadyRoundStateSnapshot | None
    latest_round: ReadyRoundStateSnapshot | None


@dataclass(frozen=True, slots=True)
class ParticipantJoinPreflight:
    tournament: Tournament
    locked_user: User | None
    existing_participant_status: str | None
    has_free_participant_slot: bool
    has_locked_deadlock_roster: bool


@dataclass(frozen=True, slots=True)
class ParticipantPageCacheEntry:
    expires_at: float
    participants: list[TournamentParticipantResponse]
    total: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class PublicWorkspaceSnapshotCacheEntry:
    expires_at: float
    tournament_id: str
    tournament_updated_at: datetime | None
    response: TournamentWorkspaceResponse


@dataclass(frozen=True, slots=True)
class WorkspaceTournamentSnapshot:
    """Column-only tournament read model for the authenticated workspace path."""

    id: str
    slug: str
    name: str
    description: str | None
    cover_url: str | None
    banner_asset_id: str | None
    visibility: str
    status: str
    format_slug: str
    admin_test_fixture: bool
    allowed_ranks: list[str]
    max_participants: int | None
    registration_starts_at: datetime | None
    registration_closes_at: datetime | None
    ready_check_starts_at: datetime | None
    ready_check_ends_at: datetime | None
    captain_selection_starts_at: datetime | None
    starts_at: datetime | None
    ends_on: date | None
    match_format: str
    semifinal_format: str | None
    final_format: str
    bracket_revision: int
    captain_response_deadline_minutes: int | None
    teams_count: int | None
    automation_ready_check_started_at: datetime | None
    automation_ready_check_closed_at: datetime | None
    automation_captain_round_started_at: datetime | None
    automation_captain_round_finalized_at: datetime | None
    automation_assignment_generated_at: datetime | None
    automation_last_error: str | None
    automation_failure_count: int
    automation_retry_after: datetime | None
    organizer_user_id: str
    profile_access_generation: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class WorkspaceParticipantSnapshot:
    id: str
    tournament_id: str
    user_id: str
    status: str
    team_id: str | None
    is_substitute: bool


@dataclass(frozen=True, slots=True)
class WorkspaceCommitmentSnapshot:
    id: str
    tournament_id: str
    assignment_run_id: str
    team_id: str
    team_name: str
    activated_at: datetime


@dataclass(frozen=True, slots=True)
class WorkspaceReadyRoundSnapshot:
    id: int
    tournament_id: str
    status: str
    eligible_participant_count: int
    initiated_by_user_id: str | None
    created_at: datetime
    closed_at: datetime | None


@dataclass(frozen=True, slots=True)
class WorkspaceConditionalTournamentSnapshot:
    """Small tournament revision and permission fields for conditional reads."""

    id: str
    organizer_user_id: str
    visibility: str
    format_slug: str
    updated_at: datetime | None
    created_at: datetime | None
    bracket_revision: int


@dataclass(frozen=True, slots=True)
class WorkspaceConditionalPreflight:
    """One-query authorization and revision snapshot for participant 304s."""

    tournament: WorkspaceConditionalTournamentSnapshot
    participant_status: str | None
    participant_count: int
    ready_round_id: int | None
    ready_count: int
    declined_count: int
    current_user_choice: str | None
    active_commitment_id: str | None
    current_user_team_id: str | None
    current_user_is_substitute: bool


@dataclass(frozen=True, slots=True)
class WorkspaceReadyCheckPreflight:
    """Ready Check common state plus the requesting user's overlay."""

    round: WorkspaceReadyRoundSnapshot | None
    ready_count: int
    declined_count: int
    current_user_choice: str | None


@dataclass(frozen=True, slots=True)
class WorkspaceBasePreflight:
    """One-query tournament, viewer access and Ready Check snapshot."""

    tournament: WorkspaceTournamentSnapshot
    organizer_display_name: str
    organizer_avatar_asset_id: str | None
    participant_count: int
    locked_roster_count: int
    participant_record: WorkspaceParticipantSnapshot | None
    active_commitment: PlayerTournamentCommitmentResponse | None
    ready_check: WorkspaceReadyCheckPreflight


_ready_check_state_cache: dict[tuple[str, int], ReadyCheckStateCacheEntry] = {}
_ready_check_state_cache_locks: dict[tuple[str, int], asyncio.Lock] = {}
_participant_page_cache: dict[
    tuple[str, str, int, int],
    ParticipantPageCacheEntry,
] = {}
_public_workspace_snapshot_cache: dict[str, PublicWorkspaceSnapshotCacheEntry] = {}


def _prune_expired_cache_entries(cache: dict[Any, Any], *, now: float) -> None:
    expired_keys = [
        key
        for key, entry in cache.items()
        if getattr(entry, "expires_at", 0.0) <= now
    ]
    for key in expired_keys:
        cache.pop(key, None)


def _trim_cache(cache: dict[Any, Any], *, max_entries: int, now: float) -> None:
    _prune_expired_cache_entries(cache, now=now)
    while len(cache) >= max_entries:
        oldest_key = next(iter(cache), None)
        if oldest_key is None:
            break
        cache.pop(oldest_key, None)


def _get_ready_check_state_cache(
    key: tuple[str, int],
) -> ReadyCheckStateCacheEntry | None:
    now = time.monotonic()
    entry = _ready_check_state_cache.get(key)
    if entry is None:
        return None
    if entry.expires_at <= now:
        _ready_check_state_cache.pop(key, None)
        _ready_check_state_cache_locks.pop(key, None)
        return None
    return entry


def _set_ready_check_state_cache(
    key: tuple[str, int],
    entry: ReadyCheckStateCacheEntry,
) -> None:
    now = time.monotonic()
    _trim_cache(
        _ready_check_state_cache,
        max_entries=READY_CHECK_STATE_CACHE_MAX_ENTRIES,
        now=now,
    )
    _ready_check_state_cache[key] = entry


def _ready_check_state_cache_lock(key: tuple[str, int]) -> asyncio.Lock:
    lock = _ready_check_state_cache_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ready_check_state_cache_locks[key] = lock
    return lock


def _get_participant_page_cache(
    key: tuple[str, str, int, int],
) -> tuple[list[TournamentParticipantResponse], int, bool] | None:
    now = time.monotonic()
    entry = _participant_page_cache.get(key)
    if entry is None:
        return None
    if entry.expires_at <= now:
        _participant_page_cache.pop(key, None)
        return None
    return entry.participants, entry.total, entry.has_more


def _set_participant_page_cache(
    key: tuple[str, str, int, int],
    participants: list[TournamentParticipantResponse],
    total: int,
    has_more: bool,
) -> None:
    now = time.monotonic()
    _trim_cache(
        _participant_page_cache,
        max_entries=PARTICIPANT_PAGE_CACHE_MAX_ENTRIES,
        now=now,
    )
    _participant_page_cache[key] = ParticipantPageCacheEntry(
        expires_at=now + PARTICIPANT_PAGE_CACHE_TTL_SECONDS,
        participants=participants,
        total=total,
        has_more=has_more,
    )


def _get_public_workspace_snapshot_cache(
    slug: str,
) -> PublicWorkspaceSnapshotCacheEntry | None:
    now = time.monotonic()
    entry = _public_workspace_snapshot_cache.get(slug)
    if entry is None:
        return None
    if entry.expires_at <= now:
        _public_workspace_snapshot_cache.pop(slug, None)
        return None
    return entry


def _set_public_workspace_snapshot_cache(
    slug: str,
    *,
    tournament_id: str,
    tournament_updated_at: datetime | None,
    response: TournamentWorkspaceResponse,
) -> None:
    now = time.monotonic()
    _trim_cache(
        _public_workspace_snapshot_cache,
        max_entries=PUBLIC_WORKSPACE_SNAPSHOT_CACHE_MAX_ENTRIES,
        now=now,
    )
    _public_workspace_snapshot_cache[slug] = PublicWorkspaceSnapshotCacheEntry(
        expires_at=now + PUBLIC_WORKSPACE_SNAPSHOT_CACHE_TTL_SECONDS,
        tournament_id=tournament_id,
        tournament_updated_at=tournament_updated_at,
        response=response,
    )


def _invalidate_participant_page_cache(tournament_id: str) -> None:
    keys = [
        key
        for key in _participant_page_cache
        if key[0] == tournament_id
    ]
    for key in keys:
        _participant_page_cache.pop(key, None)


def _invalidate_ready_check_state_cache(tournament_id: str) -> None:
    keys = [
        key
        for key in _ready_check_state_cache
        if key[0] == tournament_id
    ]
    for key in keys:
        _ready_check_state_cache.pop(key, None)
        _ready_check_state_cache_locks.pop(key, None)


def invalidate_tournament_runtime_caches(tournament_id: str) -> None:
    normalized_tournament_id = str(tournament_id)
    _invalidate_participant_page_cache(tournament_id)
    _invalidate_ready_check_state_cache(tournament_id)
    snapshot_keys = [
        slug
        for slug, entry in _public_workspace_snapshot_cache.items()
        if entry.tournament_id == normalized_tournament_id
    ]
    for slug in snapshot_keys:
        _public_workspace_snapshot_cache.pop(slug, None)


async def _refresh_tournament_read_models_after_commit(
    tournament_id: str,
    *models: Literal["teams", "workspace_detail", "bracket_summary", "bracket_full"],
) -> None:
    """Best-effort post-commit projection refresh.

    PostgreSQL remains authoritative. A projection rebuild or Redis outage is
    observable and recoverable through the bounded repair path, but must not
    turn a committed tournament mutation into a failed API response.
    """

    try:
        await refresh_tournament_read_models(tournament_id, models)
    except Exception:
        logger.exception(
            "Post-commit tournament read-model refresh failed tournament_id=%s models=%s",
            tournament_id,
            models,
        )
    await refresh_tournament_list_read_model_after_commit(tournament_id)


async def _refresh_tournament_profile_access_after_commit(slug: str) -> None:
    """Refresh profile authorization state after its DB transaction commits."""

    try:
        await refresh_tournament_profile_access_state(slug)
    except Exception:
        logger.exception(
            "Post-commit tournament profile access refresh failed slug=%s",
            slug,
        )


async def _refresh_tournament_profile_access_after_join(
    slug: str,
    user_id: str,
    *,
    expected_generation: int | None,
) -> None:
    """Use the generation-CAS fast path for a committed solo self-join."""

    try:
        updated = await add_joined_tournament_profile_viewer(
            slug,
            user_id,
            expected_generation=expected_generation,
        )
        if not updated:
            await refresh_tournament_profile_access_state(slug)
    except Exception:
        logger.exception(
            "Post-join tournament profile access refresh failed slug=%s",
            slug,
        )


register_tournament_runtime_cache_invalidator(invalidate_tournament_runtime_caches)


def _ready_round_snapshot_for_user(
    snapshot: ReadyRoundStateSnapshot | None,
    *,
    current_user_id: str,
) -> TournamentDeadlockReadyRoundResponse | None:
    if snapshot is None:
        return None
    return snapshot.response.model_copy(
        update={"current_user_choice": snapshot.choices_by_user_id.get(current_user_id)}
    )


def _ready_check_state_response_from_cache(
    entry: ReadyCheckStateCacheEntry,
    *,
    current_user_id: str,
) -> TournamentDeadlockReadyCheckStateResponse:
    active_round = _ready_round_snapshot_for_user(
        entry.active_round,
        current_user_id=current_user_id,
    )
    latest_round = _ready_round_snapshot_for_user(
        entry.latest_round,
        current_user_id=current_user_id,
    )
    return TournamentDeadlockReadyCheckStateResponse(
        active_round=active_round,
        latest_round=latest_round,
        state_version=ready_check_state_version(active_round, latest_round),
    )


def _ready_check_state_response_from_preflight(
    preflight: WorkspaceReadyCheckPreflight,
) -> TournamentDeadlockReadyCheckStateResponse:
    """Build the workspace Ready Check response from its combined read."""

    round_row = preflight.round
    if round_row is None:
        return TournamentDeadlockReadyCheckStateResponse(
            active_round=None,
            latest_round=None,
            state_version=0,
        )
    round_response = TournamentDeadlockReadyRoundResponse(
        id=round_row.id,
        tournament_id=round_row.tournament_id,
        status=round_row.status,
        eligible_participant_count=round_row.eligible_participant_count,
        ready_count=preflight.ready_count,
        declined_count=preflight.declined_count,
        initiated_by_user_id=round_row.initiated_by_user_id,
        created_at=round_row.created_at,
        closed_at=round_row.closed_at,
        current_user_choice=preflight.current_user_choice,
    )
    state_version = ready_check_state_version(round_response, round_response)
    if round_row.status == "active":
        return TournamentDeadlockReadyCheckStateResponse(
            active_round=round_response,
            latest_round=round_response,
            state_version=state_version,
        )
    return TournamentDeadlockReadyCheckStateResponse(
        active_round=None,
        latest_round=round_response,
        state_version=state_version,
    )


def tournament_with_counts_stmt(
    tournament_page=None,
) -> Select[tuple[Tournament, str, str | None, str | None, int, int]]:
    # List pages need one grouped aggregate for the bounded page.  Single
    # tournament routes, however, already constrain the outer query to one
    # row (or one invite target).  Correlated counts keep those hot reads
    # indexed to the current tournament instead of repeatedly aggregating
    # every participant/assignment row in the database.
    if tournament_page is None:
        participant_count = (
            select(func.count(TournamentParticipant.id))
            .where(
                TournamentParticipant.tournament_id == Tournament.id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
            )
            .correlate(Tournament)
            .scalar_subquery()
        )
        locked_roster_count = (
            select(func.count(TournamentDeadlockAssignmentRun.id))
            .where(
                TournamentDeadlockAssignmentRun.tournament_id == Tournament.id,
                TournamentDeadlockAssignmentRun.status == "locked",
            )
            .correlate(Tournament)
            .scalar_subquery()
        )
        return (
            select(
                Tournament,
                User.display_name.label("organizer_display_name"),
                PlayerProfile.avatar_asset_id.label("organizer_avatar_asset_id"),
                participant_count.label("participant_count"),
                locked_roster_count.label("locked_roster_count"),
            )
            .join(User, User.id == Tournament.organizer_user_id)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        )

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
    if tournament_page is not None:
        page_ids = select(tournament_page.c.id)
        participant_counts_stmt = participant_counts_stmt.where(
            TournamentParticipant.tournament_id.in_(page_ids)
        )
        locked_roster_counts_stmt = locked_roster_counts_stmt.where(
            TournamentDeadlockAssignmentRun.tournament_id.in_(page_ids)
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

    stmt = (
        select(
            Tournament,
            User.display_name.label("organizer_display_name"),
            PlayerProfile.avatar_asset_id.label("organizer_avatar_asset_id"),
            func.coalesce(participant_counts.c.participant_count, 0).label("participant_count"),
            func.coalesce(locked_roster_counts.c.locked_roster_count, 0).label("locked_roster_count"),
        )
        .join(User, User.id == Tournament.organizer_user_id)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        .outerjoin(participant_counts, participant_counts.c.tournament_id == Tournament.id)
        .outerjoin(locked_roster_counts, locked_roster_counts.c.tournament_id == Tournament.id)
    )
    if tournament_page is not None:
        stmt = stmt.join(tournament_page, tournament_page.c.id == Tournament.id)
    return stmt


_WORKSPACE_BASE_USER_ID = bindparam(
    "workspace_base_user_id",
    type_=String(36),
)
_WORKSPACE_BASE_SLUG = bindparam(
    "workspace_base_slug",
    type_=String(140),
)


def _workspace_commitment_id(user_id, tournament):
    # A long event can overlap several mutually disjoint commitments. Pick
    # one for the viewer's warning without multiplying any workspace rows.
    candidate = aliased(PlayerTournamentCommitment)
    return (
        select(candidate.id)
        .where(
            candidate.user_id == user_id,
            candidate.released_at.is_(None),
            commitment_overlaps(candidate, tournament),
        )
        .order_by(candidate.commitment_period, candidate.id)
        .limit(1)
        .correlate(Tournament)
        .scalar_subquery()
    )


def _with_workspace_team(statement: Select) -> Select:
    """Resolve the viewer's own roster slot, independent of active date commitments.

    The participant join already scopes the tournament and authenticated user.
    The unique tournament/user member key keeps the workspace a single row.
    """
    return (
        statement.add_columns(
            TournamentTeam.team_key.label("workspace_team_id"),
            (TournamentTeamMember.roster_role == "substitute").label("workspace_is_substitute"),
        )
        .outerjoin(
            TournamentTeamMember,
            and_(
                TournamentTeamMember.tournament_id == TournamentParticipant.tournament_id,
                TournamentTeamMember.user_id == TournamentParticipant.user_id,
                TournamentParticipant.status.in_(sorted(ACTIVE_PARTICIPANT_STATUSES)),
            ),
        )
        .outerjoin(
            TournamentTeam,
            and_(
                TournamentTeam.id == TournamentTeamMember.team_id,
                TournamentTeam.tournament_id == TournamentTeamMember.tournament_id,
            ),
        )
    )


def _build_workspace_base_preflight_stmt(*, include_ready_check: bool = True) -> Select:
    """Combine workspace reads without constructing ORM entities.

    Both projections use the same authorization inputs.
    Selecting labeled columns lets the hot path materialize only primitive
    snapshots, avoiding ORM identity-map and instrumentation work per read.
    """

    commitment_tournament = aliased(Tournament)
    ready_round = aliased(TournamentDeadlockReadyRound)
    selected_ready_round_id = (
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
    ready_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == ready_round.id,
            TournamentDeadlockReadyVoteCountShard.choice == "yes",
        )
        .correlate(ready_round)
        .scalar_subquery()
    )
    declined_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == ready_round.id,
            TournamentDeadlockReadyVoteCountShard.choice == "no",
        )
        .correlate(ready_round)
        .scalar_subquery()
    )
    current_user_choice = (
        select(TournamentDeadlockReadyVote.choice)
        .where(
            TournamentDeadlockReadyVote.round_id == ready_round.id,
            TournamentDeadlockReadyVote.user_id == _WORKSPACE_BASE_USER_ID,
        )
        .limit(1)
        .correlate(ready_round)
        .scalar_subquery()
    )
    tournament_columns = tuple(
        getattr(Tournament, column.name).label(f"workspace_tournament_{column.name}")
        for column in fields(WorkspaceTournamentSnapshot)
    )
    statement = (
        select(
            *tournament_columns,
            User.display_name.label("organizer_display_name"),
            PlayerProfile.avatar_asset_id.label("organizer_avatar_asset_id"),
            select(func.count(TournamentParticipant.id))
            .where(
                TournamentParticipant.tournament_id == Tournament.id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
            )
            .correlate(Tournament)
            .scalar_subquery()
            .label("participant_count"),
            select(func.count(TournamentDeadlockAssignmentRun.id))
            .where(
                TournamentDeadlockAssignmentRun.tournament_id == Tournament.id,
                TournamentDeadlockAssignmentRun.status == "locked",
            )
            .correlate(Tournament)
            .scalar_subquery()
            .label("locked_roster_count"),
            TournamentParticipant.id.label("workspace_participant_id"),
            TournamentParticipant.tournament_id.label("workspace_participant_tournament_id"),
            TournamentParticipant.user_id.label("workspace_participant_user_id"),
            TournamentParticipant.status.label("workspace_participant_status"),
            PlayerTournamentCommitment.id.label("workspace_commitment_id"),
            PlayerTournamentCommitment.tournament_id.label("workspace_commitment_tournament_id"),
            PlayerTournamentCommitment.assignment_run_id.label("workspace_commitment_assignment_run_id"),
            PlayerTournamentCommitment.team_id.label("workspace_commitment_team_id"),
            PlayerTournamentCommitment.team_name.label("workspace_commitment_team_name"),
            PlayerTournamentCommitment.activated_at.label("workspace_commitment_activated_at"),
            commitment_tournament.slug.label("commitment_tournament_slug"),
            commitment_tournament.name.label("commitment_tournament_name"),
        )
        .select_from(Tournament)
        .join(User, User.id == Tournament.organizer_user_id)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        .outerjoin(
            TournamentParticipant,
            and_(
                TournamentParticipant.tournament_id == Tournament.id,
                TournamentParticipant.user_id == _WORKSPACE_BASE_USER_ID,
            ),
        )
        .outerjoin(
            PlayerTournamentCommitment,
            PlayerTournamentCommitment.id == _workspace_commitment_id(_WORKSPACE_BASE_USER_ID, Tournament),
        )
        .outerjoin(
            commitment_tournament,
            commitment_tournament.id == PlayerTournamentCommitment.tournament_id,
        )
        .where(Tournament.slug == _WORKSPACE_BASE_SLUG)
    )
    statement = _with_workspace_team(statement)
    if not include_ready_check:
        return statement
    return statement.add_columns(
        ready_round.id.label("workspace_ready_round_id"),
        ready_round.tournament_id.label("workspace_ready_round_tournament_id"),
        ready_round.status.label("workspace_ready_round_status"),
        # Only the count crosses the wire for arrays. Legacy objects and
        # strings retain their length. NULL and invalid scalars count as zero.
        case(
            (func.json_typeof(ready_round.eligible_user_ids) == "array",
             func.to_json(func.json_array_length(ready_round.eligible_user_ids))),
            (func.json_typeof(ready_round.eligible_user_ids).in_(("object", "string")),
             ready_round.eligible_user_ids),
        ).label("workspace_ready_round_eligibility"),
        ready_round.initiated_by_user_id.label("workspace_ready_round_initiated_by_user_id"),
        ready_round.created_at.label("workspace_ready_round_created_at"),
        ready_round.closed_at.label("workspace_ready_round_closed_at"),
        ready_count.label("ready_count"),
        declined_count.label("declined_count"),
        current_user_choice.label("current_user_choice"),
    ).outerjoin(ready_round, ready_round.id == selected_ready_round_id)


_WORKSPACE_BASE_PREFLIGHT_STATEMENT = _build_workspace_base_preflight_stmt()
_WORKSPACE_BOARD_PREFLIGHT_STATEMENT = _build_workspace_base_preflight_stmt(include_ready_check=False)


def workspace_base_preflight_stmt(*, include_ready_check: bool = True) -> Select:
    """Return the cached workspace base/access query with optional Ready Check."""

    return _WORKSPACE_BASE_PREFLIGHT_STATEMENT if include_ready_check else _WORKSPACE_BOARD_PREFLIGHT_STATEMENT


def _active_commitment_response(
    commitment: PlayerTournamentCommitment | None,
    *,
    tournament_slug: str | None,
    tournament_name: str | None,
) -> PlayerTournamentCommitmentResponse | None:
    if commitment is None:
        return None
    return PlayerTournamentCommitmentResponse(
        id=commitment.id,
        tournament_id=commitment.tournament_id,
        tournament_slug=str(tournament_slug),
        tournament_name=str(tournament_name),
        assignment_run_id=commitment.assignment_run_id,
        team_id=commitment.team_id,
        team_name=commitment.team_name,
        activated_at=commitment.activated_at,
    )


async def workspace_base_preflight(
    db_session: AsyncSession,
    *,
    slug: str,
    user_id: str,
    include_ready_check: bool = True,
) -> WorkspaceBasePreflight | None:
    row = (
        await db_session.execute(
            workspace_base_preflight_stmt(include_ready_check=include_ready_check),
            {
                "workspace_base_user_id": user_id,
                "workspace_base_slug": slug,
            },
        )
    ).mappings().first()
    if row is None:
        return None
    tournament = WorkspaceTournamentSnapshot(
        **{
            column.name: (
                list(row[f"workspace_tournament_{column.name}"] or [])
                if column.name == "allowed_ranks"
                else row[f"workspace_tournament_{column.name}"]
            )
            for column in fields(WorkspaceTournamentSnapshot)
        }
    )
    participant = (
        WorkspaceParticipantSnapshot(
            id=str(row["workspace_participant_id"]),
            tournament_id=str(row["workspace_participant_tournament_id"]),
            user_id=str(row["workspace_participant_user_id"]),
            status=str(row["workspace_participant_status"]),
            team_id=row["workspace_team_id"],
            is_substitute=bool(row["workspace_is_substitute"]),
        )
        if row["workspace_participant_id"] is not None
        else None
    )
    commitment = (
        WorkspaceCommitmentSnapshot(
            id=str(row["workspace_commitment_id"]),
            tournament_id=str(row["workspace_commitment_tournament_id"]),
            assignment_run_id=str(row["workspace_commitment_assignment_run_id"]),
            team_id=str(row["workspace_commitment_team_id"]),
            team_name=str(row["workspace_commitment_team_name"]),
            activated_at=row["workspace_commitment_activated_at"],
        )
        if row["workspace_commitment_id"] is not None
        else None
    )
    eligibility = row["workspace_ready_round_eligibility"] if include_ready_check else None
    ready_round = (
        WorkspaceReadyRoundSnapshot(
            id=int(row["workspace_ready_round_id"]),
            tournament_id=str(row["workspace_ready_round_tournament_id"]),
            status=str(row["workspace_ready_round_status"]),
            eligible_participant_count=eligibility if type(eligibility) is int else len(eligibility or []),
            initiated_by_user_id=row[
                "workspace_ready_round_initiated_by_user_id"
            ],
            created_at=row["workspace_ready_round_created_at"],
            closed_at=row["workspace_ready_round_closed_at"],
        )
        if include_ready_check and row["workspace_ready_round_id"] is not None
        else None
    )
    return WorkspaceBasePreflight(
        tournament=tournament,
        organizer_display_name=str(row["organizer_display_name"]),
        organizer_avatar_asset_id=row["organizer_avatar_asset_id"],
        participant_count=int(row["participant_count"] or 0),
        locked_roster_count=int(row["locked_roster_count"] or 0),
        participant_record=participant,
        active_commitment=_active_commitment_response(
            commitment,
            tournament_slug=row["commitment_tournament_slug"],
            tournament_name=row["commitment_tournament_name"],
        ),
        ready_check=WorkspaceReadyCheckPreflight(
            round=ready_round,
            ready_count=int(row["ready_count"] or 0) if ready_round else 0,
            declined_count=int(row["declined_count"] or 0) if ready_round else 0,
            current_user_choice=row["current_user_choice"] if ready_round else None,
        ),
    )


_WORKSPACE_CONDITIONAL_USER_ID = bindparam(
    "workspace_conditional_user_id",
    type_=String(36),
)
_WORKSPACE_CONDITIONAL_SLUG = bindparam(
    "workspace_conditional_slug",
    type_=String(140),
)


def _build_workspace_conditional_preflight_stmt() -> Select:
    """Build the compact read-only snapshot used before a conditional 304.

    The full workspace needs organizer/media, bracket and workflow payloads.
    A participant refresh only needs authorization plus the values that feed
    its representation ETag. Keep those scalar lookups in one database
    round-trip so a matching refresh never opens the larger read path.
    """

    participant_count = (
        select(func.count(TournamentParticipant.id))
        .where(
            TournamentParticipant.tournament_id == Tournament.id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
        )
        .correlate(Tournament)
        .scalar_subquery()
    )
    selected_ready_round_id = (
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
    ready_round = aliased(TournamentDeadlockReadyRound)
    ready_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == ready_round.id,
            TournamentDeadlockReadyVoteCountShard.choice == "yes",
        )
        .correlate(ready_round)
        .scalar_subquery()
    )
    declined_count = (
        select(func.coalesce(func.sum(TournamentDeadlockReadyVoteCountShard.vote_count), 0))
        .where(
            TournamentDeadlockReadyVoteCountShard.round_id == ready_round.id,
            TournamentDeadlockReadyVoteCountShard.choice == "no",
        )
        .correlate(ready_round)
        .scalar_subquery()
    )
    current_user_choice = (
        select(TournamentDeadlockReadyVote.choice)
        .where(
            TournamentDeadlockReadyVote.round_id == ready_round.id,
            TournamentDeadlockReadyVote.user_id == _WORKSPACE_CONDITIONAL_USER_ID,
        )
        .limit(1)
        .correlate(ready_round)
        .scalar_subquery()
    )
    return _with_workspace_team(
        select(
            Tournament.id.label("tournament_id"),
            Tournament.organizer_user_id.label("organizer_user_id"),
            Tournament.visibility.label("visibility"),
            Tournament.format_slug.label("format_slug"),
            Tournament.updated_at.label("updated_at"),
            Tournament.created_at.label("created_at"),
            Tournament.bracket_revision.label("bracket_revision"),
            TournamentParticipant.status.label("participant_status"),
            _workspace_commitment_id(_WORKSPACE_CONDITIONAL_USER_ID, Tournament).label("active_commitment_id"),
            func.coalesce(participant_count, 0).label("participant_count"),
            ready_round.id.label("ready_round_id"),
            ready_count.label("ready_count"),
            declined_count.label("declined_count"),
            current_user_choice.label("current_user_choice"),
        )
        .select_from(Tournament)
        .outerjoin(
            TournamentParticipant,
            and_(
                TournamentParticipant.tournament_id == Tournament.id,
                TournamentParticipant.user_id == _WORKSPACE_CONDITIONAL_USER_ID,
            ),
        )
        .outerjoin(ready_round, ready_round.id == selected_ready_round_id)
        .where(Tournament.slug == _WORKSPACE_CONDITIONAL_SLUG)
    )


_WORKSPACE_CONDITIONAL_PREFLIGHT_STATEMENT = _build_workspace_conditional_preflight_stmt()


def workspace_conditional_preflight_stmt() -> Select:
    """Return the cached SQL shape for the conditional workspace preflight."""

    return _WORKSPACE_CONDITIONAL_PREFLIGHT_STATEMENT


async def workspace_conditional_preflight(
    db_session: AsyncSession,
    *,
    slug: str,
    user_id: str,
) -> WorkspaceConditionalPreflight | None:
    row = (
        await db_session.execute(
            workspace_conditional_preflight_stmt(),
            {
                "workspace_conditional_user_id": user_id,
                "workspace_conditional_slug": slug,
            },
        )
    ).mappings().first()
    if row is None:
        return None
    return WorkspaceConditionalPreflight(
        tournament=WorkspaceConditionalTournamentSnapshot(
            id=str(row["tournament_id"]),
            organizer_user_id=str(row["organizer_user_id"]),
            visibility=str(row["visibility"]),
            format_slug=str(row["format_slug"]),
            updated_at=row["updated_at"],
            created_at=row["created_at"],
            bracket_revision=int(row["bracket_revision"] or 0),
        ),
        participant_status=row["participant_status"],
        participant_count=int(row["participant_count"] or 0),
        ready_round_id=(
            int(row["ready_round_id"]) if row["ready_round_id"] is not None else None
        ),
        ready_count=int(row["ready_count"] or 0),
        declined_count=int(row["declined_count"] or 0),
        current_user_choice=row["current_user_choice"],
        active_commitment_id=row["active_commitment_id"],
        current_user_team_id=row["workspace_team_id"],
        current_user_is_substitute=bool(row["workspace_is_substitute"]),
    )


def serialize_tournament(
    tournament: Tournament,
    organizer_display_name: str,
    participant_count: int,
    *,
    cover_media: MediaDescriptorResponse | None = None,
    organizer_avatar_media: MediaDescriptorResponse | None = None,
    has_locked_deadlock_roster: bool = False,
    current_user_participant_status: str | None = None,
    invite_code: str | None = None,
) -> TournamentResponse:
    return TournamentResponse(
        id=tournament.id,
        slug=tournament.slug,
        name=tournament.name,
        description=tournament.description,
        cover_url=compatibility_media_url(
            cover_media,
            preferred_variant="banner-1120",
        ),
        cover_media=cover_media,
        visibility=tournament.visibility,
        invite_code=invite_code,
        status=tournament.status,
        format_slug=tournament.format_slug,
        organizer_user_id=tournament.organizer_user_id,
        organizer_display_name=organizer_display_name,
        organizer_avatar_url=compatibility_media_url(
            organizer_avatar_media,
            preferred_variant="avatar-256",
        ),
        organizer_avatar_media=organizer_avatar_media,
        participant_count=participant_count,
        allowed_ranks=list(tournament.allowed_ranks or []),
        max_participants=tournament.max_participants,
        has_locked_deadlock_roster=has_locked_deadlock_roster,
        current_user_participant_status=current_user_participant_status,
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
        state_version=tournament_state_version(
            tournament,
            participant_count=participant_count,
        ),
    )


def serialize_tournament_card(
    tournament: Tournament | TournamentListReadModel,
    organizer_display_name: str | None,
    participant_count: int,
    *,
    cover_media: MediaDescriptorResponse | None = None,
    organizer_avatar_media: MediaDescriptorResponse | None = None,
    current_user_participant_status: str | None = None,
) -> TournamentCardResponse:
    """Serialize only the fields needed to render a catalogue card."""

    return TournamentCardResponse(
        id=tournament.id,
        slug=tournament.slug,
        name=tournament.name,
        cover_url=compatibility_media_url(
            cover_media,
            preferred_variant="banner-1120",
        ),
        cover_media=cover_media,
        visibility=tournament.visibility,
        status=tournament.status,
        format_slug=tournament.format_slug,
        organizer_user_id=tournament.organizer_user_id,
        organizer_display_name=organizer_display_name,
        organizer_avatar_url=compatibility_media_url(
            organizer_avatar_media,
            preferred_variant="avatar-256",
        ),
        organizer_avatar_media=organizer_avatar_media,
        participant_count=participant_count,
        allowed_ranks=list(tournament.allowed_ranks or []),
        max_participants=tournament.max_participants,
        current_user_participant_status=current_user_participant_status,
        registration_starts_at=tournament.registration_starts_at,
        registration_closes_at=tournament.registration_closes_at,
        starts_at=tournament.starts_at,
        ends_on=tournament.ends_on,
        teams_count=tournament.teams_count,
        created_at=tournament.created_at,
    )


async def tournament_media_descriptors(
    db_session: AsyncSession,
    tournament: Tournament,
    *,
    organizer_avatar_asset_id: str | None | object = _ORGANIZER_AVATAR_ASSET_ID_UNSET,
) -> tuple[MediaDescriptorResponse | None, MediaDescriptorResponse | None]:
    if organizer_avatar_asset_id is _ORGANIZER_AVATAR_ASSET_ID_UNSET:
        organizer_avatar_asset_id = await db_session.scalar(
            select(PlayerProfile.avatar_asset_id).where(
                PlayerProfile.user_id == tournament.organizer_user_id
            )
        )
    descriptors = await load_media_descriptors(
        db_session,
        (tournament.banner_asset_id, organizer_avatar_asset_id),
    )
    return (
        descriptors.get(tournament.banner_asset_id) if tournament.banner_asset_id else None,
        descriptors.get(organizer_avatar_asset_id) if organizer_avatar_asset_id else None,
    )


def serialize_participant(
    participant: TournamentParticipant,
    display_name: str,
) -> TournamentParticipantResponse:
    return TournamentParticipantResponse(
        id=participant.id,
        tournament_id=participant.tournament_id,
        user_id=participant.user_id,
        display_name=display_name,
        status=participant.status,
        entry_type=participant.entry_type,
        team_name=participant.team_name,
        moderation_note=participant.moderation_note,
        moderated_at=participant.moderated_at,
        moderated_by_user_id=participant.moderated_by_user_id,
        created_at=participant.created_at,
    )


def serialize_match(
    match: TournamentMatch,
    *,
    tournament_status: str,
    latest_round_number: int,
) -> TournamentMatchResponse:
    next_statuses = (
        ()
        if tournament_status in {"completed", "cancelled"}
        else available_match_statuses(
            match.status,
            tournament_status=tournament_status,
            current_round_number=match.round_number,
            latest_round_number=latest_round_number,
        )
    )
    return TournamentMatchResponse(
        id=match.id,
        tournament_id=match.tournament_id,
        title=match.title,
        round_number=match.round_number,
        sequence_number=match.sequence_number,
        home_label=match.home_label,
        away_label=match.away_label,
        home_team_id=match.home_team_id,
        away_team_id=match.away_team_id,
        winner_team_id=match.winner_team_id,
        home_source_match_id=match.home_source_match_id,
        away_source_match_id=match.away_source_match_id,
        scheduled_at=match.scheduled_at.astimezone(UTC) if match.scheduled_at is not None else None,
        status=match.status,
        home_score=match.home_score,
        away_score=match.away_score,
        winner_side=match.winner_side,
        report_note=match.report_note,
        reported_by_user_id=match.reported_by_user_id,
        reported_at=match.reported_at,
        created_at=match.created_at,
        available_next_statuses=list(next_statuses),
    )


def serialize_invite(
    tournament: Tournament,
    invite: TournamentInvite,
    *,
    now: datetime,
) -> TournamentInviteResponse:
    return TournamentInviteResponse(
        id=invite.id,
        tournament_id=invite.tournament_id,
        code=invite.code,
        note=invite.note,
        max_uses=invite.max_uses,
        use_count=invite.use_count,
        remaining_uses=remaining_invite_uses(invite.max_uses, invite.use_count),
        expires_at=invite.expires_at,
        revoked_at=invite.revoked_at,
        last_claimed_by_user_id=invite.last_claimed_by_user_id,
        last_claimed_at=invite.last_claimed_at,
        created_at=invite.created_at,
        is_active=invite_is_active(
            max_uses=invite.max_uses,
            use_count=invite.use_count,
            revoked_at=invite.revoked_at,
            expires_at=invite.expires_at,
            now=now,
        ),
    )


def serialize_deadlock_profile(profile: DeadlockProfile) -> DeadlockProfileResponse:
    return DeadlockProfileResponse.model_validate(profile)


async def get_tournament_or_404(db_session: AsyncSession, slug: str) -> Tournament:
    tournament = await db_session.scalar(select(Tournament).where(Tournament.slug == slug))
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    return tournament


async def _lock_managed_bracket(db_session: AsyncSession, slug: str, auth_session) -> Tournament:
    # Fail unauthorized requests without taking the aggregate lock. The
    # organizer or lifecycle may have changed while a manager waited for it.
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_manager(auth_session, tournament)
    tournament = await lock_tournament_for_bracket(db_session, tournament.id)
    ensure_tournament_manager(auth_session, tournament)
    return tournament


async def match_and_rounds_or_404(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    match_id: str,
) -> tuple[TournamentMatch, int, int | None]:
    """Fetch one match, the current round and the final round used for formats.

    Three slots from the reverse index distinguish a final, two semifinals
    awaiting seeding and an earlier round. No round count query is needed.
    """
    top = (
        select(TournamentMatch.round_number)
        .where(TournamentMatch.tournament_id == tournament_id)
        .order_by(TournamentMatch.round_number.desc())
        .limit(3)
        .subquery()
    )
    rows = (await db_session.execute(
        select(TournamentMatch, top.c.round_number)
        .join(top, true())
        .where(TournamentMatch.id == match_id, TournamentMatch.tournament_id == tournament_id)
    )).all()
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found.")
    rounds = [row[1] for row in rows]
    return rows[0][0], max(rounds), format_final_round(rounds)


async def tournament_matches_in_order(
    db_session: AsyncSession,
    *,
    tournament_id: str,
) -> list[TournamentMatch]:
    return (
        await db_session.scalars(
            select(TournamentMatch)
            .where(TournamentMatch.tournament_id == tournament_id)
            .order_by(
                TournamentMatch.round_number.asc(),
                TournamentMatch.sequence_number.asc(),
                TournamentMatch.created_at.asc(),
            )
        )
    ).all()


async def _commit_bracket_change(db_session: AsyncSession, tournament: Tournament) -> None:
    """Commit an advanced bracket revision and keep the catalog current.

    Viewer projections are revision checked and filled on demand. Rebuilding
    all three here would read every member and profile on every score change.
    The non-expiring session retains the match fields for this response.
    """
    await db_session.commit()
    await refresh_tournament_list_read_model_after_commit(tournament.id)


async def _commit_bracket_summary(
    db_session: AsyncSession,
    tournament: Tournament,
    auth_session,
    encoding: SummaryEncoding,
) -> Response:
    # Validate and encode the exact new graph while holding the tournament
    # lock. A projection failure must roll back the mutation and audit.
    await db_session.flush()
    bracket = await build_tournament_bracket_response(
        db_session,
        tournament=tournament,
        auth_session=auth_session,
        has_participant_record=False,
        include_team_members=False,
        use_read_model_cache=False,
    )
    response = encoded_bracket_summary(
        bracket,
        encoding=encoding,
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie, Accept-Encoding"},
        public=False,
    )
    await _commit_bracket_change(db_session, tournament)
    return response


async def get_participant_or_404(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    participant_id: str,
) -> TournamentParticipant:
    participant = await db_session.scalar(
        select(TournamentParticipant).where(
            TournamentParticipant.id == participant_id,
            TournamentParticipant.tournament_id == tournament_id,
        )
    )
    if participant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")
    return participant


async def get_invite_or_404(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    invite_id: str,
) -> TournamentInvite:
    invite = await db_session.scalar(
        select(TournamentInvite).where(
            TournamentInvite.id == invite_id,
            TournamentInvite.tournament_id == tournament_id,
        )
    )
    if invite is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found.")
    return invite


def ensure_tournament_organizer(auth_session, tournament: Tournament) -> None:
    if tournament.organizer_user_id != auth_session.user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the organizer can manage this tournament.",
        )


def ensure_tournament_manager(auth_session, tournament: Tournament) -> None:
    if (
        tournament.organizer_user_id != auth_session.user.id
        and not auth_session_has_admin_role(auth_session)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the organizer or a platform admin can manage this tournament.",
        )


def auth_session_has_admin_role(auth_session) -> bool:
    if auth_session is None:
        return False
    return "admin" in auth_session.role_slugs or "superadmin" in auth_session.role_slugs


def ensure_tournament_summary_visible(
    tournament: Tournament,
    auth_session,
    *,
    has_valid_invite_code: bool = False,
) -> None:
    try:
        is_visible = can_view_tournament_summary(
            tournament_visibility=tournament.visibility,
            has_authenticated_user=auth_session is not None or has_valid_invite_code,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if is_visible:
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required to view invite-only tournaments.",
    )


def ensure_tournament_workspace_visible(
    tournament: Tournament,
    *,
    auth_session,
    has_participant_record: bool,
    has_valid_invite_code: bool = False,
) -> None:
    try:
        is_visible = can_view_tournament_workspace(
            tournament_visibility=tournament.visibility,
            is_participant=has_participant_record,
            is_organizer=auth_session is not None and tournament.organizer_user_id == auth_session.user.id,
            is_admin=auth_session_has_admin_role(auth_session),
            has_valid_invite_code=has_valid_invite_code,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if is_visible:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "Tournament roster, bracket, and match data require a valid invite "
            "code, active membership, the organizer role, or a platform admin role."
        ),
    )


def ensure_deadlock_tournament_format(tournament: Tournament) -> None:
    if not is_solo_tournament_format(tournament.format_slug):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock workflow is available only for solo tournaments.",
        )


async def participant_count_for_tournament(db_session: AsyncSession, tournament_id: str) -> int:
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(TournamentParticipant)
            .where(
                TournamentParticipant.tournament_id == tournament_id,
                TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
            )
        )
        or 0
    )


def auth_session_can_create_public_tournaments(auth_session) -> bool:
    return auth_session_has_admin_role(auth_session) or (
        int(auth_session.user.public_tournament_credits or 0) > 0
    )


async def consume_tournament_creation_allowance(
    db_session: AsyncSession,
    *,
    organizer_user_id: str,
    visibility: str,
    now: datetime,
) -> tuple[str, int]:
    organizer = await db_session.scalar(
        select(User)
        .where(User.id == organizer_user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if organizer is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organizer account not found.",
        )

    if visibility == "public":
        credits = int(organizer.public_tournament_credits or 0)
        if credits <= 0:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account has no public tournament credits.",
            )
        organizer.public_tournament_credits = credits - 1
        return "public_credit", organizer.public_tournament_credits

    monthly_remaining = await private_tournament_monthly_remaining(
        db_session,
        organizer_user_id=organizer.id,
        now=now,
    )
    if monthly_remaining > 0:
        return "private_monthly_base", int(organizer.private_tournament_credits or 0)

    credits = int(organizer.private_tournament_credits or 0)
    if credits <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account has used its monthly private tournament and has no "
                "additional private tournament credits."
            ),
        )
    organizer.private_tournament_credits = credits - 1
    return "private_credit", organizer.private_tournament_credits


def ensure_tournament_schedule_is_future(
    payload: TournamentCreateRequest,
    *,
    now: datetime,
) -> None:
    schedule = (
        ("Registration start", payload.registration_starts_at),
        ("Registration close", payload.registration_closes_at),
        ("Ready-check start", payload.ready_check_starts_at),
        ("Ready-check end", payload.ready_check_ends_at),
        ("Team formation start", payload.captain_selection_starts_at),
        ("Tournament start", payload.starts_at),
    )
    for label, value in schedule:
        if value is not None and value <= now:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"{label} must be in the future.",
            )


_JOIN_RANK = select(DeadlockProfile.rank).where(
    DeadlockProfile.user_id == bindparam("rank_user_id", type_=String(36))
)
_JOIN_INVITE = select(TournamentInvite.revoked_at, TournamentInvite.expires_at).where(
    TournamentInvite.tournament_id == bindparam("invite_tournament_id", type_=String(36)),
    # Never cast the supplied code to the column length and truncate a suffix.
    TournamentInvite.code == bindparam("invite_code", type_=String()),
)
_JOIN_INVITE_WITH_RANK = _JOIN_INVITE.add_columns(_JOIN_RANK.scalar_subquery().label("player_rank"))


async def ensure_participant_join_limits(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    user_id: str,
) -> None:
    player_rank = (
        await db_session.scalar(_JOIN_RANK, {"rank_user_id": user_id})
        if tournament.allowed_ranks else None
    )
    if tournament.max_participants is not None and not await has_free_participant_slot(
        db_session,
        tournament_id=tournament.id,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tournament participant limit has been reached.",
        )
    try:
        ensure_tournament_rank_allows_join(
            allowed_ranks=tournament.allowed_ranks,
            player_rank=player_rank,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


def ensure_participant_join_limits_from_values(
    *,
    tournament: Tournament,
    player_rank: str | None,
    has_free_participant_slot: bool,
) -> None:
    """Validate rank and capacity using a durable slot snapshot."""
    try:
        if tournament.max_participants is not None and not has_free_participant_slot:
            raise TournamentWorkflowError(
                "Tournament participant limit has been reached."
            )
        ensure_tournament_rank_allows_join(
            allowed_ranks=tournament.allowed_ranks,
            player_rank=player_rank,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


def _build_join_preflight_stmt() -> Select:
    # Tournament is already locked in the route dependency. Lock only the
    # actor inside the subquery so a missing account differs from a missing
    # tournament. Rank and invite validity need a fresh post-wait snapshot.
    actor = aliased(User, PARTICIPATION_USER_LOCK.subquery())
    existing_status = (
        select(TournamentParticipant.status)
        .where(
            TournamentParticipant.tournament_id == Tournament.id,
            TournamentParticipant.user_id == bindparam("participation_user_id", type_=String(36)),
        )
        .scalar_subquery()
    )
    free_slot = (
        select(TournamentParticipantSlot.id)
        .where(
            TournamentParticipantSlot.tournament_id == Tournament.id,
            TournamentParticipantSlot.participant_id.is_(None),
        )
        .limit(1)
        .exists()
    )
    active_participant_count = (
        select(func.count(TournamentParticipant.id))
        .where(
            TournamentParticipant.tournament_id == Tournament.id,
            TournamentParticipant.status.not_in(("withdrawn", "disqualified")),
        )
        .scalar_subquery()
    )
    # Avoid scanning slots for unlimited events and count participants only
    # for sparse capacities after the free inventory is exhausted.
    free_slot = case(
        (Tournament.max_participants.is_(None), True),
        (free_slot, True),
        (
            Tournament.max_participants > PARTICIPANT_SLOT_MATERIALIZATION_LIMIT,
            active_participant_count < Tournament.max_participants,
        ),
        else_=False,
    )
    locked_roster = (
        select(TournamentDeadlockAssignmentRun.id)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == Tournament.id,
            TournamentDeadlockAssignmentRun.status == "locked",
        )
        .exists()
    )
    return (
        select(
            Tournament,
            actor,
            existing_status.label("existing_participant_status"),
            free_slot.label("has_free_participant_slot"),
            locked_roster.label("has_locked_deadlock_roster"),
        )
        .select_from(Tournament)
        .outerjoin(actor, true())
        .where(Tournament.slug == bindparam("join_slug", type_=String(140)))
        .execution_options(populate_existing=True)
    )


_JOIN_PREFLIGHT_STATEMENT = _build_join_preflight_stmt()


async def participant_join_preflight(
    db_session: AsyncSession,
    *,
    slug: str,
    user_id: str,
) -> ParticipantJoinPreflight | None:
    row = (
        await db_session.execute(
            _JOIN_PREFLIGHT_STATEMENT,
            {"join_slug": slug, "participation_user_id": user_id},
        )
    ).first()
    if row is None:
        return None
    return ParticipantJoinPreflight(
        tournament=row[0],
        locked_user=row[1],
        existing_participant_status=row.existing_participant_status,
        has_free_participant_slot=bool(row.has_free_participant_slot),
        has_locked_deadlock_roster=bool(row.has_locked_deadlock_roster),
    )


def ensure_distinct_match_sides(home_label: str, away_label: str) -> None:
    if home_label.casefold() == away_label.casefold():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Home and away sides must be different.",
        )


def deadlock_match_label_for_team(team_id: str) -> str:
    return f"Team {team_id}"


def sort_deadlock_team_id(team_id: str) -> tuple[int, str] | tuple[float, str]:
    normalized = str(team_id).strip()
    if normalized.isdigit():
        return (int(normalized), normalized)
    return (float("inf"), normalized)


async def locked_deadlock_team_labels_for_tournament(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    source_assignment_run_id: str | None = None,
) -> list[str]:
    conditions = [TournamentTeam.tournament_id == tournament_id]
    if source_assignment_run_id is not None:
        conditions.append(
            TournamentTeam.source_assignment_run_id == source_assignment_run_id
        )
    team_ids = (await db_session.scalars(select(TournamentTeam.team_key).where(*conditions))).all()
    ordered_team_ids = sorted(
        {str(team_id).strip() for team_id in team_ids if str(team_id).strip()},
        key=sort_deadlock_team_id,
    )
    return [deadlock_match_label_for_team(team_id) for team_id in ordered_team_ids]


def deadlock_team_id_from_match_label(label: str | None) -> str | None:
    if label is None:
        return None
    normalized = str(label).strip()
    prefix = "Team "
    if not normalized.startswith(prefix):
        return None
    team_id = normalized[len(prefix):].strip()
    return team_id or None


@dataclass(frozen=True, slots=True)
class TournamentTeamMemberProfile:
    handle: str
    avatar_url: str | None


async def deadlock_assignment_member_profiles(
    db_session: AsyncSession,
    members: Iterable[TournamentTeamMember],
) -> dict[str, TournamentTeamMemberProfile]:
    user_ids = {str(member.user_id) for member in members}
    if not user_ids:
        return {}
    rows = (
        await db_session.execute(
            select(
                User.id,
                PlayerProfile.handle,
                PlayerProfile.display_name,
                User.display_name,
                PlayerProfile.avatar_asset_id,
            )
            .select_from(User)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .where(User.id.in_(user_ids))
        )
    ).tuples().all()
    return await resolve_bracket_member_profiles(db_session, rows)


async def resolve_bracket_member_profiles(
    db_session: AsyncSession,
    rows: Sequence[tuple[str, str | None, str | None, str, str | None]],
) -> dict[str, TournamentTeamMemberProfile]:
    media_descriptors = await load_media_descriptors(
        db_session,
        tuple(row[4] for row in rows),
    )
    return {
        str(user_id): TournamentTeamMemberProfile(
            handle=str(handle or profile_display_name or user_display_name or "Игрок"),
            avatar_url=compatibility_media_url(
                media_descriptors.get(avatar_asset_id) if avatar_asset_id else None,
                preferred_variant="avatar-256",
            ),
        )
        for (
            user_id,
            handle,
            profile_display_name,
            user_display_name,
            avatar_asset_id,
        ) in rows
    }


def serialize_deadlock_bracket_teams(
    teams: Sequence[TournamentTeam | BracketSummaryTeam | BracketRosterTeam],
    team_members: Sequence[TournamentTeamMember | BracketRosterMember],
    *,
    include_members: bool = True,
    member_profiles: dict[str, TournamentTeamMemberProfile] | None = None,
) -> list[TournamentBracketTeamResponse]:
    if not teams:
        return []
    strength_order = strength_seed_teams(
        [
            {
                "team_id": team.team_key,
                "starter_strength": team.starter_strength,
            }
            for team in teams
        ]
    )
    team_by_id = {str(team.team_key).strip(): team for team in teams}
    ordered_teams = [team_by_id[seeded.team_id] for seeded in strength_order]
    members_by_team: dict[str, list[TournamentTeamMember | BracketRosterMember]] = {}
    for member in team_members:
        members_by_team.setdefault(str(member.team_id), []).append(member)
    resolved_member_profiles = member_profiles or {}
    serialized_teams: list[TournamentBracketTeamResponse] = []
    for seed, team in enumerate(ordered_teams, start=1):
        team_id = str(team.team_key).strip()
        captain_id = str(team.captain_user_id) if team.captain_user_id else None
        members: list[TournamentBracketTeamMemberResponse] = []
        if include_members:
            for roster_member in members_by_team.get(str(team.id), []):
                member_profile = resolved_member_profiles.get(str(roster_member.user_id))
                members.append(
                    TournamentBracketTeamMemberResponse(
                        user_id=str(roster_member.user_id),
                        handle=(
                            member_profile.handle
                            if member_profile is not None
                            else "Unknown"
                        ),
                        avatar_url=(
                            member_profile.avatar_url
                            if member_profile is not None
                            else None
                        ),
                        rank=roster_member.rank,
                        subrank=roster_member.subrank,
                        is_captain=roster_member.roster_role == "captain",
                        is_substitute=roster_member.roster_role == "substitute",
                        roles=roster_member.roles if isinstance(roster_member, BracketRosterMember) else None,
                        heroes=roster_member.heroes if isinstance(roster_member, BracketRosterMember) else None,
                    )
                )
        serialized_teams.append(
            TournamentBracketTeamResponse(
                id=team_id,
                name=team.name,
                seed=seed,
                starter_strength=round(float(team.starter_strength or 0.0), 4),
                starter_average_strength=round(float(team.starter_average_strength or 0.0), 4),
                captain_id=captain_id,
                members=members,
            )
        )
    return serialized_teams


def serialize_bracket_match_projection(
    match: TournamentMatch | BracketSummaryMatch,
    *,
    tournament: Tournament,
    total_rounds: int | None,
) -> TournamentBracketMatchResponse:
    team_a_id = match.home_team_id or deadlock_team_id_from_match_label(match.home_label)
    team_b_id = match.away_team_id or deadlock_team_id_from_match_label(match.away_label)
    winner_team_id = match.winner_team_id
    if winner_team_id is None and match.winner_side == "home":
        winner_team_id = team_a_id
    elif winner_team_id is None and match.winner_side == "away":
        winner_team_id = team_b_id
    return TournamentBracketMatchResponse(
        id=match.id,
        round_number=match.round_number,
        match_order=match.sequence_number,
        sequence_number=match.sequence_number,
        team_a_id=team_a_id,
        team_b_id=team_b_id,
        home_label=match.home_label,
        away_label=match.away_label,
        score_a=match.home_score,
        score_b=match.away_score,
        home_score=match.home_score,
        away_score=match.away_score,
        winner_team_id=winner_team_id,
        winner_side=match.winner_side,
        home_source_match_id=match.home_source_match_id,
        away_source_match_id=match.away_source_match_id,
        status=match.status,
        match_format=match_format_for_round(
            round_number=match.round_number,
            final_round=total_rounds,
            match_format=tournament.match_format,
            semifinal_format=tournament.semifinal_format,
            final_format=tournament.final_format,
        ),
        ready=bool(team_a_id and team_b_id),
        scheduled_at=match.scheduled_at,
        round_scheduled_at=match.round_scheduled_at,
        schedule_override=match.schedule_override or match.scheduled_at != match.round_scheduled_at,
    )


def winner_label_for_match(match: TournamentMatch) -> str | None:
    if match.winner_side == "home":
        return match.home_label
    if match.winner_side == "away":
        return match.away_label
    return None


def normalize_invite_code(code: object) -> str:
    """Keep legacy body-code compatibility normalization out of bearer reads.

    The claim/join body contracts predate the private bearer boundary and
    retain their historical cleanup behavior. New invite creation, code-status
    lookup and every bearer query use ``normalize_strict_invite_code`` instead;
    they must reject raw invalid credentials rather than repair them.
    """

    return "".join(char for char in str(code or "").upper() if char.isalnum())


async def valid_invite_code_for_tournament(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    invite_code: str | None,
) -> bool:
    """Validate a non-consuming bearer code for one exact tournament.

    Revocation and expiry are the only durable code validity controls. Legacy
    usage counters are intentionally absent from this read-only lookup.
    """

    if tournament.visibility != "invite_only":
        return False
    normalized = normalize_strict_invite_code(invite_code)
    if not normalized:
        return False
    invite_id = await db_session.scalar(
        select(TournamentInvite.id).where(
            TournamentInvite.tournament_id == tournament.id,
            TournamentInvite.code == normalized,
            TournamentInvite.revoked_at.is_(None),
            (TournamentInvite.expires_at.is_(None) | (TournamentInvite.expires_at > datetime.now(UTC))),
        )
    )
    return bool(
        invite_id is not None
    )


def normalized_team_name(entry_type: str, team_name: str | None) -> str | None:
    normalized = (team_name or "").strip() or None
    try:
        ensure_solo_entry(entry_type, normalized)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    return None


async def ensure_no_existing_participant(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    user_id: str,
) -> None:
    existing_participant = await db_session.scalar(
        select(TournamentParticipant).where(
            TournamentParticipant.tournament_id == tournament_id,
            TournamentParticipant.user_id == user_id,
        )
    )
    if existing_participant is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This user is already registered in the tournament.",
        )


async def participant_display_name_for_user(db_session: AsyncSession, user_id: str) -> str:
    display_name = await db_session.scalar(
        select(func.coalesce(PlayerProfile.display_name, User.display_name))
        .select_from(User)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        .where(User.id == user_id)
    )
    return display_name or "Unknown"


async def joined_participant_for_user(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    user_id: str,
) -> TournamentParticipant | None:
    return await db_session.scalar(
        select(TournamentParticipant).where(
            TournamentParticipant.tournament_id == tournament_id,
            TournamentParticipant.user_id == user_id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
        )
    )


async def participant_for_user(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    user_id: str,
) -> TournamentParticipant | None:
    return await db_session.scalar(
        select(TournamentParticipant).where(
            TournamentParticipant.tournament_id == tournament_id,
            TournamentParticipant.user_id == user_id,
        )
    )


async def workspace_access_for_user(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    user_id: str,
) -> tuple[WorkspaceParticipantSnapshot | None, PlayerTournamentCommitmentResponse | None]:
    commitment_tournament = aliased(Tournament)
    row = (
        await db_session.execute(_with_workspace_team(
            select(
                TournamentParticipant,
                PlayerTournamentCommitment,
                commitment_tournament.slug,
                commitment_tournament.name,
            )
            .select_from(User)
            .outerjoin(
                TournamentParticipant,
                (TournamentParticipant.tournament_id == tournament_id)
                & (TournamentParticipant.user_id == User.id),
            )
            .outerjoin(
                PlayerTournamentCommitment,
                PlayerTournamentCommitment.id == _workspace_commitment_id(user_id, tournament_id),
            )
            .outerjoin(
                commitment_tournament,
                commitment_tournament.id == PlayerTournamentCommitment.tournament_id,
            )
            .where(User.id == user_id)
        ))
    ).first()
    if row is None:
        return None, None
    return (
        WorkspaceParticipantSnapshot(
            id=row[0].id,
            tournament_id=row[0].tournament_id,
            user_id=row[0].user_id,
            status=row[0].status,
            team_id=row.workspace_team_id,
            is_substitute=bool(row.workspace_is_substitute),
        ) if row[0] is not None else None,
        _active_commitment_response(
            row[1],
            tournament_slug=row[2],
            tournament_name=row[3],
        ),
    )


def can_view_tournament_workspace_data(
    tournament: Tournament,
    *,
    auth_session,
    has_participant_record: bool,
    has_valid_invite_code: bool = False,
) -> bool:
    if tournament.visibility == "invite_only" and auth_session is None and not has_valid_invite_code:
        return False
    try:
        return can_view_tournament_workspace(
            tournament_visibility=tournament.visibility,
            is_participant=has_participant_record,
            is_organizer=auth_session is not None and tournament.organizer_user_id == auth_session.user.id,
            is_admin=auth_session_has_admin_role(auth_session),
            has_valid_invite_code=has_valid_invite_code,
        )
    except TournamentWorkflowError:
        return False


def validated_workspace_invite_code(
    *,
    invite_code_record: TournamentInvite | None,
    has_valid_invite_code: bool,
    workspace_visible: bool,
    participant_record: TournamentParticipant | None,
) -> str | None:
    """Return only the exact invite code validated for this request.

    Workspace responses intentionally omit manager/default invite discovery.
    If a bearer read is authorized, echoing the matching stored code is safe
    for the existing share flow; selecting another unrevoked invite would leak
    an A/B code and could expose a revoked/expired value.
    """

    if not workspace_visible or not has_valid_invite_code:
        return None
    # Active participants already have membership and should not receive a
    # code merely because they supplied one. Anonymous and inactive viewers
    # may receive only the exact validated presented code.
    if participant_record is not None and not participant_status_is_inactive(
        participant_record.status
    ):
        return None
    return invite_code_record.code if invite_code_record is not None else None


async def registration_preview(
    db_session: AsyncSession, tournament_id: str, *, expected_generation: int, participant_user_id: str | None,
) -> list[TournamentRegistrationPreview]:
    # The participant trigger bumps this generation on every membership
    # change. Test it once in the same statement snapshot as the preview.
    current_generation = select(Tournament.id).where(
        Tournament.id == tournament_id,
        Tournament.profile_access_generation == expected_generation,
    ).exists()
    # Keep one replacement for an immediate local withdrawal. Limit the
    # ordered registrations before resolving any profile or media fields.
    earliest = (
        select(TournamentParticipant.user_id, TournamentParticipant.created_at, TournamentParticipant.id)
        .where(
            current_generation,
            TournamentParticipant.tournament_id == tournament_id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
        )
        .order_by(TournamentParticipant.created_at, TournamentParticipant.id)
        .limit(6 if participant_user_id else 5)
        .subquery()
    )
    rows = (await db_session.execute(
        select(earliest.c.user_id, PlayerProfile.avatar_asset_id)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == earliest.c.user_id)
        .order_by(earliest.c.created_at, earliest.c.id)
    )).all()
    # Only a positive count reaches this query. An empty result means the
    # workspace must recheck access and counts before it can publish a view.
    if not rows:
        raise TournamentViewChanged
    if not any(user_id == participant_user_id for user_id, _ in rows[:5]):
        rows = rows[:5]
    descriptors = await load_media_descriptors(db_session, tuple(asset_id for _, asset_id in rows))
    return [
        TournamentRegistrationPreview(
            user_id=user_id,
            avatar_url=compatibility_media_url(
                descriptors.get(asset_id) if asset_id else None, preferred_variant="avatar-128",
            ),
        )
        for user_id, asset_id in rows
    ]


async def tournament_participant_page(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    search: str | None = None,
    limit: int = PARTICIPANT_LIST_DEFAULT_LIMIT,
    offset: int = 0,
    use_read_model_cache: bool = True,
) -> tuple[list[TournamentParticipantResponse], int, bool]:
    normalized_search = search.strip() if isinstance(search, str) else ""
    cache_key = (tournament_id, normalized_search.casefold(), int(limit), int(offset))
    cached_page = _get_participant_page_cache(cache_key) if use_read_model_cache else None
    if cached_page is not None:
        return cached_page

    participant_filters = [
        TournamentParticipant.tournament_id == tournament_id,
        TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
    ]
    search_candidate_users = None
    if normalized_search:
        search_pattern = f"%{normalized_search.casefold()}%"
        search_candidate_users = union(
            select(PlayerProfile.user_id.label("user_id")).where(
                func.lower(PlayerProfile.display_name).like(search_pattern),
            ),
            select(PlayerProfile.user_id.label("user_id")).where(
                func.lower(PlayerProfile.handle).like(search_pattern),
            ),
            select(User.id.label("user_id")).where(
                func.lower(User.display_name).like(search_pattern),
            ),
        ).cte("participant_search_candidate_users")

    total_count_stmt = select(func.count()).select_from(TournamentParticipant)
    if search_candidate_users is not None:
        total_count_stmt = total_count_stmt.join(
            search_candidate_users,
            search_candidate_users.c.user_id == TournamentParticipant.user_id,
        )
    total_count_stmt = total_count_stmt.where(*participant_filters).scalar_subquery()

    rows_stmt = (
        select(
            TournamentParticipant,
            func.coalesce(PlayerProfile.display_name, User.display_name).label("display_name"),
            total_count_stmt.label("total_count"),
        )
        .join(User, User.id == TournamentParticipant.user_id)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == TournamentParticipant.user_id)
        .where(*participant_filters)
        .order_by(TournamentParticipant.created_at.asc(), TournamentParticipant.id.asc())
        .limit(limit)
        .offset(offset)
    )
    if search_candidate_users is not None:
        rows_stmt = rows_stmt.join(
            search_candidate_users,
            search_candidate_users.c.user_id == TournamentParticipant.user_id,
        )

    rows = (await db_session.execute(rows_stmt)).all()
    if rows:
        total = int(rows[0].total_count or 0)
    elif offset > 0:
        fallback_count_stmt = select(func.count()).select_from(TournamentParticipant)
        if search_candidate_users is not None:
            fallback_count_stmt = fallback_count_stmt.join(
                search_candidate_users,
                search_candidate_users.c.user_id == TournamentParticipant.user_id,
            )
        fallback_count_stmt = fallback_count_stmt.where(*participant_filters)
        total = int(
            await db_session.scalar(
                fallback_count_stmt
            )
            or 0
        )
    else:
        total = 0
    participants = [
        serialize_participant(participant, display_name)
        for participant, display_name, _total_count in rows
    ]
    has_more = offset + len(rows) < total
    if use_read_model_cache:
        _set_participant_page_cache(cache_key, participants, total, has_more)
    return participants, total, has_more






































































async def serialize_deadlock_captain_round(
    db_session: AsyncSession,
    round_row: TournamentDeadlockCaptainRound,
    *,
    current_user_id: str | None = None,
    include_entries: bool = False,
) -> TournamentDeadlockCaptainRoundResponse:
    entry_rows = await deadlock_captain_entries_for_round(db_session, round_id=round_row.id)
    round_state = CaptainRoundState.from_entries(
        round_id=round_row.id,
        teams_count=round_row.teams_count,
        status=round_row.status,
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

    profile_rows_by_user_id: dict[str, dict[str, object]] = {}
    user_ids = [row.user_id for row in entry_rows]
    if user_ids:
        frozen = await load_ready_profile_snapshot(
            db_session,
            tournament_id=round_row.tournament_id,
            round_id=round_row.source_ready_round_id,
        )
        profile_query = (
            select(
                User.id.label("user_id"),
                func.coalesce(PlayerProfile.display_name, User.display_name).label("display_name"),
            )
            .select_from(User)
            .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
            .where(User.id.in_(user_ids))
        )
        if frozen is None:
            profile_query = profile_query.outerjoin(
                DeadlockProfile, DeadlockProfile.user_id == User.id
            ).add_columns(
                DeadlockProfile.rank,
                DeadlockProfile.subrank,
                DeadlockProfile.playtime,
                DeadlockProfile.captain_priority,
            )
        details = await db_session.execute(profile_query)
        profile_rows_by_user_id = {
            str(row.user_id): {
                **(frozen.get(row.user_id, {}) if frozen is not None else row._mapping),
                "display_name": row.display_name,
            }
            for row in details
        }

    serialized_entries: list[TournamentDeadlockCaptainEntryResponse] = []
    current_user_entry: TournamentDeadlockCaptainEntryResponse | None = None
    for row in entry_rows:
        profile_row = profile_rows_by_user_id.get(row.user_id, {})
        rank = profile_row.get("rank")
        subrank = int(profile_row["subrank"]) if profile_row.get("subrank") is not None else None
        playtime = str(profile_row["playtime"]) if profile_row.get("playtime") is not None else None
        strength = None
        if rank is not None and subrank is not None and playtime is not None:
            strength = round(float(calculate_player_strength(str(rank), subrank, playtime)), 4)

        serialized_entry = TournamentDeadlockCaptainEntryResponse(
            user_id=row.user_id,
            display_name=str(profile_row.get("display_name") or "Unknown"),
            rank=str(rank) if rank is not None else None,
            subrank=subrank,
            playtime=playtime,
            captain_priority=(
                str(profile_row["captain_priority"])
                if profile_row.get("captain_priority") is not None
                else None
            ),
            captain_priority_bucket=(
                captain_priority_bucket(str(rank), profile_row.get("captain_priority"))
                if rank is not None
                else None
            ),
            strength=strength,
            offer_order=row.offer_order,
            state=row.state,
            assigned_team_id=row.assigned_team_id,
            responded_at=row.responded_at,
            updated_at=row.updated_at,
        )
        if include_entries:
            serialized_entries.append(serialized_entry)
        if current_user_id is not None and row.user_id == current_user_id:
            current_user_entry = serialized_entry

    return TournamentDeadlockCaptainRoundResponse(
        id=round_row.id,
        tournament_id=round_row.tournament_id,
        source_ready_round_id=round_row.source_ready_round_id,
        teams_count=round_row.teams_count,
        status=round_row.status,
        candidate_count=round_state.candidate_count,
        accepted_count=round_state.accepted_count,
        offered_count=round_state.offered_count,
        declined_count=round_state.declined_count,
        queued_count=round_state.queued_count,
        assigned_count=round_state.assigned_count,
        initiated_by_user_id=round_row.initiated_by_user_id,
        created_at=round_row.created_at,
        closed_at=round_row.closed_at,
        finalized_at=round_row.finalized_at,
        can_finalize=round_state.can_finalize,
        current_user_entry=current_user_entry,
        entries=serialized_entries,
    )


def serialize_deadlock_auto_assignment_run(
    run_row: TournamentDeadlockAssignmentRun,
    *,
    freshness: AutoAssignmentRunFreshness | None = None,
) -> TournamentDeadlockAutoAssignmentRunResponse:
    snapshot = dict(run_row.result_snapshot or {})
    return TournamentDeadlockAutoAssignmentRunResponse(
        id=run_row.id,
        tournament_id=run_row.tournament_id,
        source_captain_round_id=run_row.source_captain_round_id,
        source_ready_round_id=run_row.source_ready_round_id,
        created_by_user_id=run_row.created_by_user_id,
        status=run_row.status,
        published_at=run_row.published_at,
        published_by_user_id=run_row.published_by_user_id,
        locked_at=run_row.locked_at,
        locked_by_user_id=run_row.locked_by_user_id,
        summary_text=run_row.summary_text,
        teams=list(snapshot.get("teams") or []),
        optimization_summary=dict(snapshot.get("optimization_summary") or {}),
        preference_metrics=dict(snapshot.get("preference_metrics") or {}),
        candidate_pool_user_ids=[str(user_id) for user_id in list(run_row.candidate_pool_user_ids or [])],
        leftover_user_ids=[str(user_id) for user_id in list(run_row.leftover_user_ids or [])],
        is_stale=freshness.is_stale if freshness is not None else False,
        stale_reasons=list(freshness.stale_reasons if freshness is not None else ()),
        created_at=run_row.created_at,
    )


async def build_tournament_bracket_response(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    auth_session,
    has_participant_record: bool | None = None,
    has_valid_invite_code: bool = False,
    include_team_members: bool = True,
    team_key: str | None = None,
    use_read_model_cache: bool = True,
) -> TournamentBracketResponse:
    if has_participant_record is None:
        has_participant_record = False
        if auth_session is not None:
            participant = await participant_for_user(
                db_session, tournament_id=tournament.id, user_id=auth_session.user.id,
            )
            has_participant_record = participant is not None and (
                team_key is None or participant.status in ACTIVE_PARTICIPANT_STATUSES
            )
    ensure_tournament_workspace_visible(
        tournament,
        auth_session=auth_session,
        has_participant_record=has_participant_record,
        has_valid_invite_code=has_valid_invite_code,
    )
    can_manage = bool(
        auth_session is not None
        and (
            tournament.organizer_user_id == auth_session.user.id
            or auth_session_has_admin_role(auth_session)
        )
    )
    async def build_uncached() -> TournamentBracketResponse:
        if team_key is not None:
            match_rows = []
            team_rows, team_member_rows = await load_bracket_roster_rows(
                db_session, tournament_id=tournament.id, team_key=team_key,
                include_gameplay=can_manage or (auth_session is not None and has_participant_record),
            )
            member_profiles = await resolve_bracket_member_profiles(
                db_session,
                [
                    (row.user_id, row.handle, row.profile_display_name, row.user_display_name, row.avatar_asset_id)
                    for row in team_member_rows
                ],
            )
            if use_read_model_cache:
                await ensure_current_tournament_version(db_session, tournament.id, tournament_state_version(tournament))
        elif include_team_members:
            match_rows = await tournament_matches_in_order(db_session, tournament_id=tournament.id)
            team_rows, team_member_rows = await load_tournament_team_state(
                db_session, tournament_id=tournament.id, include_members=True,
            )
            member_profiles = await deadlock_assignment_member_profiles(db_session, team_member_rows)
        else:
            match_rows, team_rows = await load_bracket_summary_rows(db_session, tournament_id=tournament.id)
            team_member_rows, member_profiles = [], {}
        teams = serialize_deadlock_bracket_teams(
            team_rows,
            team_member_rows,
            include_members=include_team_members,
            member_profiles=member_profiles,
        )
        total_rounds = final_round_number(match_rows)
        if team_key is not None and teams:
            # A single team cannot establish its seed in the full draw.
            teams[0].seed = None
        bracket_status = "pending"
        if match_rows or (team_key is not None and tournament.bracket_revision):
            bracket_status = "ready"
        elif teams:
            bracket_status = "teams_ready"
        return TournamentBracketResponse(
            tournament_id=tournament.id,
            tournament_status=tournament.status,
            status=bracket_status,
            revision=int(tournament.bracket_revision or 0),
            can_manage=can_manage,
            capabilities=bracket_capabilities(
                tournament_status=tournament.status,
                can_manage=can_manage,
            ),
            teams=teams,
            matches=[
                serialize_bracket_match_projection(
                    match,
                    tournament=tournament,
                    total_rounds=total_rounds,
                )
                for match in match_rows
            ],
        )

    # Structural bracket data is shared for ordinary viewers. Manager
    # capabilities remain request-specific and therefore bypass this cache.
    if team_key is None and not can_manage and use_read_model_cache:
        read_model = "bracket_full" if include_team_members else "bracket_summary"
        return await read_model_read_or_build(
            read_session=db_session,
            tournament_id=tournament.id,
            model=read_model,
            revision=tournament_state_version(tournament),
            response_model=TournamentBracketResponse,
            builder=build_uncached,
        )
    return await build_uncached()


async def build_tournament_workspace_detail_bracket_response(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    can_manage: bool,
    summary: bool = False,
    use_read_model_cache: bool = True,
) -> TournamentBracketResponse:
    if tournament.status == "registration_open":
        return TournamentBracketResponse(
            tournament_id=tournament.id,
            tournament_status=tournament.status,
            status="pending",
            revision=int(tournament.bracket_revision or 0),
            can_manage=can_manage,
            capabilities=bracket_capabilities(
                tournament_status=tournament.status,
                can_manage=can_manage,
            ),
            teams=[],
            matches=[],
        )

    async def build_uncached() -> TournamentBracketResponse:
        if summary:
            team_rows = await load_bracket_team_rows(db_session, tournament_id=tournament.id)
            teams = serialize_deadlock_bracket_teams(team_rows, (), include_members=False)
            if use_read_model_cache:
                await ensure_current_tournament_version(db_session, tournament.id, tournament_state_version(tournament))
        else:
            team_rows, team_member_rows = await load_tournament_team_state(
                db_session, tournament_id=tournament.id, include_members=True,
            )
            teams = serialize_deadlock_bracket_teams(
                team_rows, team_member_rows,
                member_profiles=await deadlock_assignment_member_profiles(db_session, team_member_rows),
            )
        bracket_status = "pending"
        if int(tournament.bracket_revision or 0) > 0:
            bracket_status = "ready"
        elif teams:
            bracket_status = "teams_ready"

        return TournamentBracketResponse(
            tournament_id=tournament.id,
            tournament_status=tournament.status,
            status=bracket_status,
            revision=int(tournament.bracket_revision or 0),
            can_manage=can_manage,
            capabilities=bracket_capabilities(
                tournament_status=tournament.status,
                can_manage=can_manage,
            ),
            teams=teams,
            matches=[],
        )

    if not summary and not can_manage and use_read_model_cache:
        return await read_model_read_or_build(
            read_session=db_session,
            tournament_id=tournament.id,
            model="workspace_detail",
            revision=tournament_state_version(tournament),
            response_model=TournamentBracketResponse,
            builder=build_uncached,
        )
    return await build_uncached()


def build_tournament_workspace_bracket_summary_response(
    *,
    tournament: Tournament,
    can_manage: bool,
) -> TournamentBracketResponse:
    bracket_status = "ready" if int(tournament.bracket_revision or 0) > 0 else "pending"
    return TournamentBracketResponse(
        tournament_id=tournament.id,
        tournament_status=tournament.status,
        status=bracket_status,
        revision=int(tournament.bracket_revision or 0),
        can_manage=can_manage,
        capabilities=bracket_capabilities(
            tournament_status=tournament.status,
            can_manage=can_manage,
        ),
        teams=[],
        matches=[],
    )


async def build_deadlock_ready_check_state_response(
    db_session: AsyncSession,
    *,
    tournament_id: str,
    current_user_id: str,
    tournament_bracket_revision: int | None = None,
    active_round: TournamentDeadlockReadyRound | None = None,
    latest_round: TournamentDeadlockReadyRound | None = None,
    rounds_loaded: bool = False,
) -> TournamentDeadlockReadyCheckStateResponse:
    loaded_rounds = rounds_loaded
    loaded_active_round = active_round
    loaded_latest_round = latest_round

    async def load_ready_rounds() -> tuple[TournamentDeadlockReadyRound | None, TournamentDeadlockReadyRound | None]:
        nonlocal loaded_active_round, loaded_latest_round, loaded_rounds
        if not loaded_rounds:
            loaded_active_round, loaded_latest_round = await deadlock_ready_state_round_for_tournament(
                db_session,
                tournament_id=tournament_id,
            )
            loaded_rounds = True
        return loaded_active_round, loaded_latest_round

    cache_revision = int(tournament_bracket_revision or 0)
    cache_key = (tournament_id, cache_revision)
    if cache_revision > 0:
        cached_state = _get_ready_check_state_cache(cache_key)
        if cached_state is not None:
            return _ready_check_state_response_from_cache(
                cached_state,
                current_user_id=current_user_id,
            )

    if cache_revision > 0:
        async with _ready_check_state_cache_lock(cache_key):
            cached_state = _get_ready_check_state_cache(cache_key)
            if cached_state is not None:
                return _ready_check_state_response_from_cache(
                    cached_state,
                    current_user_id=current_user_id,
                )
            active_round, latest_round = await load_ready_rounds()
            if (
                active_round is None
                and latest_round is not None
                and latest_round.status == "closed"
            ):
                cached_state = ReadyCheckStateCacheEntry(
                    expires_at=time.monotonic() + READY_CHECK_STATE_CACHE_TTL_SECONDS,
                    active_round=None,
                    latest_round=await build_deadlock_ready_round_state_snapshot(
                        db_session,
                        latest_round,
                    ),
                )
                _set_ready_check_state_cache(cache_key, cached_state)
                return _ready_check_state_response_from_cache(
                    cached_state,
                    current_user_id=current_user_id,
                )
    elif not loaded_rounds:
        # The read-mix fixture uses an active Ready Check with no bracket
        # revision. Combine the round, counter shards and viewer choice into
        # one query; do not cache mutable vote counts across requests.
        return await deadlock_ready_state_response_for_tournament(
            db_session,
            tournament_id=tournament_id,
            current_user_id=current_user_id,
        )
    else:
        active_round, latest_round = await load_ready_rounds()

    active_response = (
        await serialize_deadlock_ready_round(
            db_session,
            active_round,
            current_user_id=current_user_id,
        )
        if active_round is not None
        else None
    )
    latest_response: TournamentDeadlockReadyRoundResponse | None = None
    if latest_round is not None:
        if active_round is not None and latest_round.id == active_round.id:
            latest_response = active_response
        else:
            latest_response = await serialize_deadlock_ready_round(
                db_session,
                latest_round,
                current_user_id=current_user_id,
            )
    return TournamentDeadlockReadyCheckStateResponse(
        active_round=active_response,
        latest_round=latest_response,
        state_version=ready_check_state_version(active_response, latest_response),
    )


async def build_deadlock_auto_assignment_state_response(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    auth_session,
    include_freshness: bool,
    latest_run: TournamentDeadlockAssignmentRun | None = None,
    published_run: TournamentDeadlockAssignmentRun | None = None,
    assignment_runs_loaded: bool = False,
) -> TournamentDeadlockAutoAssignmentStateResponse:
    current_user_id = auth_session.user.id
    is_organizer = tournament.organizer_user_id == current_user_id
    if not assignment_runs_loaded:
        latest_run, published_run = await deadlock_auto_assignment_state_runs_for_tournament(
            db_session,
            tournament_id=tournament.id,
        )
    current_inputs = (
        await deadlock_latest_auto_assignment_inputs_for_tournament(
            db_session,
            tournament_id=tournament.id,
        )
        if include_freshness and (latest_run is not None or published_run is not None)
        else None
    )
    latest_run_freshness = (
        await deadlock_auto_assignment_run_freshness(
            db_session,
            tournament_id=tournament.id,
            run_row=latest_run,
            current_inputs=current_inputs,
        )
        if include_freshness and latest_run is not None
        else None
    )
    published_run_freshness = (
        await deadlock_auto_assignment_run_freshness(
            db_session,
            tournament_id=tournament.id,
            run_row=published_run,
            current_inputs=current_inputs,
        )
        if include_freshness and published_run is not None
        else None
    )
    return TournamentDeadlockAutoAssignmentStateResponse(
        latest_run=(
            serialize_deadlock_auto_assignment_run(
                latest_run,
                freshness=latest_run_freshness,
            )
            if is_organizer and latest_run is not None
            else None
        ),
        published_run=(
            serialize_deadlock_auto_assignment_run(
                published_run,
                freshness=published_run_freshness,
            )
            if published_run is not None
            else None
        ),
    )






async def create_participant(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    user: User,
    entry_type: str,
    team_name: str | None,
) -> TournamentParticipant:
    try:
        ensure_solo_entry(entry_type, team_name)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    # Direct, fixture and admin callers enter through this locking boundary.
    locked_user = await lock_user_for_participation(db_session, user_id=user.id)
    return await _insert_participant_for_locked_user(
        db_session,
        tournament=tournament,
        user=locked_user,
        entry_type=entry_type,
        team_name=team_name,
    )


async def _insert_participant_for_locked_user(
    db_session: AsyncSession,
    *,
    tournament: Tournament,
    user: User,
    entry_type: str,
    team_name: str | None,
) -> TournamentParticipant:
    """Insert a validated solo entry with Tournament then User still locked."""
    ensure_user_can_participate(user)
    return await insert_participant_with_capacity(
        db_session, tournament=tournament, user_id=user.id,
        entry_type=entry_type, team_name=team_name,
    )


async def generate_unique_invite_code(db_session: AsyncSession) -> str:
    for _ in range(8):
        code = "".join(secrets.choice(INVITE_CODE_ALPHABET) for _ in range(10))
        # Keep generated credentials on the same strict contract as supplied
        # codes. This should be tautological for the fixed alphabet, but makes
        # the invariant explicit at the only other invite-creation boundary.
        if normalize_strict_invite_code(code) != code:
            continue
        existing = await db_session.scalar(
            select(TournamentInvite.id).where(TournamentInvite.code == code)
        )
        if existing is None:
            return code
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Failed to generate a unique invite code.",
    )


async def invite_code_is_available(db_session: AsyncSession, code: str) -> bool:
    normalized_code = normalize_strict_invite_code(code)
    if normalized_code is None:
        return False
    existing = await db_session.scalar(
        select(TournamentInvite.id).where(TournamentInvite.code == normalized_code)
    )
    return existing is None


def tournament_cursor_sort(
    *,
    participants_sort: str | None = None,
    date_sort: str | None = None,
) -> str:
    if participants_sort in {"asc", "desc"}:
        return f"participants_{participants_sort}"
    if date_sort in {"nearest", "farthest"}:
        return f"starts_{date_sort}"
    return "created_desc"


def _cursor_datetime(payload: dict[str, Any], key: str, *, allow_none: bool = False) -> datetime | None:
    value = payload.get(key)
    if value is None and allow_none:
        return None
    if not isinstance(value, str):
        raise CursorDecodeError(f"Cursor field {key!r} is invalid.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise CursorDecodeError(f"Cursor field {key!r} is invalid.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CursorDecodeError(f"Cursor field {key!r} must include a timezone.")
    return parsed


def decode_tournament_cursor(cursor: str | None, *, sort_key: str) -> dict[str, Any] | None:
    if cursor is None:
        return None
    try:
        payload = decode_cursor(cursor)
        if payload.get("v") != TOURNAMENT_CURSOR_VERSION:
            raise CursorDecodeError("Cursor version is unsupported.")
        if payload.get("sort") != sort_key:
            raise CursorDecodeError("Cursor does not match the requested sort.")
        cursor_id = payload.get("id")
        if not isinstance(cursor_id, str) or not cursor_id:
            raise CursorDecodeError("Cursor id is invalid.")
        _cursor_datetime(payload, "created_at")
        if sort_key.startswith("starts_"):
            _cursor_datetime(payload, "starts_at", allow_none=True)
        elif sort_key.startswith("participants_"):
            participant_count = payload.get("participant_count")
            if isinstance(participant_count, bool) or not isinstance(participant_count, int) or participant_count < 0:
                raise CursorDecodeError("Cursor participant count is invalid.")
        return payload
    except CursorDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid tournament pagination cursor.",
        ) from exc


def encode_tournament_cursor(
    tournament: Any,
    *,
    sort_key: str,
    participant_count: int | None = None,
) -> str:
    payload: dict[str, object] = {
        "v": TOURNAMENT_CURSOR_VERSION,
        "sort": sort_key,
        "id": tournament.id,
        "created_at": tournament.created_at.isoformat(),
    }
    if sort_key.startswith("starts_"):
        payload["starts_at"] = tournament.starts_at.isoformat() if tournament.starts_at else None
    elif sort_key.startswith("participants_"):
        if participant_count is None:
            raise ValueError("Participant count is required for participant cursors.")
        payload["participant_count"] = participant_count
    return encode_cursor(payload)


def tournament_cursor_filter(
    cursor: dict[str, Any] | None,
    *,
    sort_key: str,
    participant_count_for_sort=None,
    created_at_column=None,
    id_column=None,
    starts_at_column=None,
):
    if cursor is None:
        return None

    created_at_column = (
        Tournament.created_at if created_at_column is None else created_at_column
    )
    id_column = Tournament.id if id_column is None else id_column
    starts_at_column = (
        Tournament.starts_at if starts_at_column is None else starts_at_column
    )
    created_at = _cursor_datetime(cursor, "created_at")
    assert created_at is not None
    cursor_id = cursor["id"]
    created_and_id = tuple_(created_at_column, id_column)
    cursor_created_and_id = tuple_(created_at, cursor_id)
    if sort_key == "created_desc":
        return created_and_id < cursor_created_and_id

    if sort_key.startswith("starts_"):
        starts_at = _cursor_datetime(cursor, "starts_at", allow_none=True)
        if starts_at is None:
            return and_(
                starts_at_column.is_(None),
                created_and_id < cursor_created_and_id,
            )
        same_position = and_(
            starts_at_column == starts_at,
            created_and_id < cursor_created_and_id,
        )
        if sort_key == "starts_nearest":
            return or_(
                starts_at_column > starts_at,
                starts_at_column.is_(None),
                same_position,
            )
        return or_(
            starts_at_column < starts_at,
            starts_at_column.is_(None),
            same_position,
        )

    participant_count = cursor["participant_count"]
    assert participant_count_for_sort is not None
    same_position = and_(
        participant_count_for_sort == participant_count,
        created_and_id < cursor_created_and_id,
    )
    if sort_key == "participants_asc":
        return or_(participant_count_for_sort > participant_count, same_position)
    return or_(participant_count_for_sort < participant_count, same_position)


def tournament_search_filter(
    search: str | None,
    *,
    name_column=None,
    organizer_display_name_column=None,
):
    normalized_search = search.strip() if isinstance(search, str) else ""
    if not normalized_search:
        return None
    name_column = Tournament.name if name_column is None else name_column
    organizer_display_name_column = (
        User.display_name
        if organizer_display_name_column is None
        else organizer_display_name_column
    )
    search_pattern = f"%{normalized_search.lower()}%"
    return or_(
        func.lower(name_column).like(search_pattern),
        func.lower(organizer_display_name_column).like(search_pattern),
    )


def tournament_allowed_rank_filter(rank: Sequence[str], *, allowed_ranks_column=None):
    allowed_rank_filter = normalize_tournament_allowed_ranks(rank)
    if not allowed_rank_filter:
        return None
    allowed_ranks_column = (
        Tournament.allowed_ranks
        if allowed_ranks_column is None
        else allowed_ranks_column
    )
    return or_(
        allowed_ranks_column.is_(None),
        func.jsonb_array_length(allowed_ranks_column) == 0,
        allowed_ranks_column.has_any(postgresql.array(list(allowed_rank_filter))),
    )


def _set_tournament_list_headers(
    response: Response,
    *,
    limit: int,
    has_more: bool,
    next_cursor: str | None,
) -> None:
    set_cursor_pagination_headers(
        response,
        limit=limit,
        has_more=has_more,
        next_cursor=next_cursor,
    )
    response.headers["Cache-Control"] = (
        "public, max-age=5, s-maxage=15, stale-while-revalidate=30"
    )
    response.headers["Access-Control-Expose-Headers"] = PAGINATION_EXPOSE_HEADERS


def _tournament_list_response(
    entry: PublicTournamentListCacheEntry,
) -> Response:
    """Return the already validated catalogue DTOs as their canonical JSON."""

    response = Response(content=entry.body, media_type="application/json")
    _set_tournament_list_headers(
        response,
        limit=entry.limit,
        has_more=entry.has_more,
        next_cursor=entry.next_cursor,
    )
    return response


_TOURNAMENT_CARD_LIST_ADAPTER = TypeAdapter(list[TournamentCardResponse])


def _tournament_list_body(items: Sequence[TournamentCardResponse]) -> bytes:
    return _TOURNAMENT_CARD_LIST_ADAPTER.dump_json(
        items,
        by_alias=True,
        exclude_unset=False,
        exclude_defaults=False,
        exclude_none=False,
    )


@router.get("", response_model=list[TournamentCardResponse])
async def list_tournaments(
    search: str | None = Query(default=None, max_length=120),
    rank: list[str] = Query(default_factory=list),
    open_registration: bool = Query(default=False),
    status_filter: str | None = Query(
        default=None,
        alias="status",
        pattern="^(registration_open|registration_closed|in_progress|completed|cancelled)$",
    ),
    participants_sort: str | None = Query(default=None, pattern="^(asc|desc)$"),
    date_sort: str | None = Query(default=None, pattern="^(nearest|farthest)$"),
    limit: int = Query(
        default=TOURNAMENT_LIST_DEFAULT_LIMIT,
        ge=1,
        le=TOURNAMENT_LIST_MAX_LIMIT,
    ),
    cursor: str | None = Query(default=None, max_length=2048),
    db_session: AsyncSession = Depends(get_lazy_db_session),
) -> Response:
    # Validate before key normalization: unsupported ranks or an empty cursor
    # must not alias an otherwise valid page on a warm cache.
    try:
        rank = list(normalize_tournament_allowed_ranks(rank))
    except TournamentWorkflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid tournament rank filter.",
        ) from exc
    sort_key = tournament_cursor_sort(
        participants_sort=participants_sort,
        date_sort=date_sort,
    )
    decoded_cursor = decode_tournament_cursor(cursor, sort_key=sort_key)
    cache_key = public_tournament_list_cache_key(
        search=search,
        rank=rank,
        open_registration=open_registration,
        status_filter=status_filter,
        participants_sort=participants_sort,
        date_sort=date_sort,
        limit=limit,
        cursor=cursor,
    )

    async def build() -> PublicTournamentListCacheEntry:
        try:
            return await _load_public_tournament_page(
                db_session,
                search=search,
                rank=rank,
                open_registration=open_registration,
                status_filter=status_filter,
                participants_sort=participants_sort,
                date_sort=date_sort,
                limit=limit,
                sort_key=sort_key,
                decoded_cursor=decoded_cursor,
            )
        finally:
            await release_db_connection(db_session)

    entry = await get_or_build_public_tournament_list(cache_key, build)
    return _tournament_list_response(entry)


async def _load_public_tournament_page(
    db_session: AsyncSession,
    *,
    search: str | None,
    rank: list[str],
    open_registration: bool,
    status_filter: str | None,
    participants_sort: str | None,
    date_sort: str | None,
    limit: int,
    sort_key: str,
    decoded_cursor: dict[str, Any] | None,
) -> PublicTournamentListCacheEntry:
    projection = TournamentListReadModel
    filters = [
        projection.visibility == "public",
        projection.format_slug == SOLO_TOURNAMENT_FORMAT,
    ]
    search_filter = tournament_search_filter(
        search,
        name_column=projection.name,
        organizer_display_name_column=projection.organizer_display_name,
    )
    if search_filter is not None:
        filters.append(search_filter)
    if open_registration:
        filters.append(projection.status == "registration_open")
    if status_filter:
        filters.append(projection.status == status_filter)

    rank_filter = tournament_allowed_rank_filter(
        rank,
        allowed_ranks_column=projection.allowed_ranks,
    )
    if rank_filter is not None:
        filters.append(rank_filter)

    page_stmt = select(projection).where(*filters)
    cursor_filter = tournament_cursor_filter(
        decoded_cursor,
        sort_key=sort_key,
        participant_count_for_sort=projection.participant_count,
        created_at_column=projection.created_at,
        id_column=projection.id,
        starts_at_column=projection.starts_at,
    )
    if cursor_filter is not None:
        page_stmt = page_stmt.where(cursor_filter)

    if participants_sort == "asc":
        page_stmt = page_stmt.order_by(
            projection.participant_count.asc(),
            projection.created_at.desc(),
            projection.id.desc(),
        )
    elif participants_sort == "desc":
        page_stmt = page_stmt.order_by(
            projection.participant_count.desc(),
            projection.created_at.desc(),
            projection.id.desc(),
        )
    elif date_sort == "nearest":
        page_stmt = page_stmt.order_by(
            projection.starts_at.asc().nulls_last(),
            projection.created_at.desc(),
            projection.id.desc(),
        )
    elif date_sort == "farthest":
        page_stmt = page_stmt.order_by(
            projection.starts_at.desc().nulls_last(),
            projection.created_at.desc(),
            projection.id.desc(),
        )
    else:
        page_stmt = page_stmt.order_by(
            projection.created_at.desc(),
            projection.id.desc(),
        )

    await checkout_db_connection(db_session)
    rows = list((await db_session.execute(page_stmt.limit(limit + 1))).scalars().all())
    has_more = len(rows) > limit
    if has_more:
        rows = rows[:limit]

    media_descriptors = await load_media_descriptors(
        db_session,
        tuple(
            asset_id
            for row in rows
            for asset_id in (row.banner_asset_id, row.organizer_avatar_asset_id)
        ),
    )
    serialized = [
        serialize_tournament_card(
            row,
            row.organizer_display_name,
            int(row.participant_count),
            cover_media=media_descriptors.get(row.banner_asset_id)
            if row.banner_asset_id
            else None,
            organizer_avatar_media=media_descriptors.get(row.organizer_avatar_asset_id)
            if row.organizer_avatar_asset_id
            else None,
        )
        for row in rows
    ]
    next_cursor = (
        encode_tournament_cursor(
            rows[-1],
            sort_key=sort_key,
            participant_count=(
                int(rows[-1].participant_count)
                if sort_key.startswith("participants_")
                else None
            ),
        )
        if has_more and rows
        else None
    )
    return PublicTournamentListCacheEntry(
        body=_tournament_list_body(serialized),
        limit=limit,
        has_more=has_more,
        next_cursor=next_cursor,
    )


@router.get("/mine", response_model=list[TournamentCardResponse])
async def list_my_tournaments(
    response: Response,
    scope_filter: str | None = Query(
        default=None,
        alias="scope",
        pattern="^(mine|registered)$",
    ),
    search: str | None = Query(default=None, max_length=120),
    rank: list[str] = Query(default_factory=list),
    status_filter: str | None = Query(
        default=None,
        alias="status",
        pattern="^(registration_open|registration_closed|in_progress|completed|cancelled)$",
    ),
    date_sort: str | None = Query(default=None, pattern="^(nearest|farthest)$"),
    limit: int = Query(
        default=TOURNAMENT_LIST_DEFAULT_LIMIT,
        ge=1,
        le=TOURNAMENT_LIST_MAX_LIMIT,
    ),
    cursor: str | None = Query(default=None, max_length=2048),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[TournamentCardResponse]:
    projection = TournamentListReadModel
    current_user_participations = (
        select(
            TournamentParticipant.tournament_id.label("tournament_id"),
            TournamentParticipant.status.label("current_user_participant_status"),
        )
        .where(
            TournamentParticipant.user_id == auth_session.user.id,
            TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
        )
        .cte("current_user_participations")
    )
    organizer_tournament_ids = select(
        projection.id.label("tournament_id")
    ).where(projection.organizer_user_id == auth_session.user.id)
    registered_tournament_ids = select(
        current_user_participations.c.tournament_id
    )
    visible_tournament_ids = None
    if scope_filter == "mine":
        # Keep the common organizer view on the projection's composite index;
        # the participant CTE is still left-joined below for the returned
        # current-user status.
        filters = [
            projection.format_slug == SOLO_TOURNAMENT_FORMAT,
            projection.organizer_user_id == auth_session.user.id,
        ]
    elif scope_filter == "registered":
        visible_tournament_ids = registered_tournament_ids
        filters = [projection.format_slug == SOLO_TOURNAMENT_FORMAT]
    else:
        visible_tournament_ids = union(
            organizer_tournament_ids,
            registered_tournament_ids,
        )
        filters = [projection.format_slug == SOLO_TOURNAMENT_FORMAT]
    if visible_tournament_ids is not None:
        visible_tournament_ids = visible_tournament_ids.cte("my_tournament_ids")

    search_filter = tournament_search_filter(
        search,
        name_column=projection.name,
        organizer_display_name_column=projection.organizer_display_name,
    )
    if search_filter is not None:
        filters.append(search_filter)
    if status_filter:
        filters.append(projection.status == status_filter)

    rank_filter = tournament_allowed_rank_filter(
        rank,
        allowed_ranks_column=projection.allowed_ranks,
    )
    if rank_filter is not None:
        filters.append(rank_filter)

    sort_key = tournament_cursor_sort(date_sort=date_sort)
    decoded_cursor = decode_tournament_cursor(cursor, sort_key=sort_key)
    page_stmt = (
        select(projection, current_user_participations.c.current_user_participant_status)
        .outerjoin(
            current_user_participations,
            current_user_participations.c.tournament_id == projection.id,
        )
        .where(*filters)
    )
    if visible_tournament_ids is not None:
        page_stmt = page_stmt.join(
            visible_tournament_ids,
            visible_tournament_ids.c.tournament_id == projection.id,
        )
    cursor_filter = tournament_cursor_filter(
        decoded_cursor,
        sort_key=sort_key,
        created_at_column=projection.created_at,
        id_column=projection.id,
        starts_at_column=projection.starts_at,
    )
    if cursor_filter is not None:
        page_stmt = page_stmt.where(cursor_filter)

    if date_sort == "nearest":
        page_stmt = page_stmt.order_by(
            projection.starts_at.asc().nulls_last(),
            projection.created_at.desc(),
            projection.id.desc(),
        )
    elif date_sort == "farthest":
        page_stmt = page_stmt.order_by(
            projection.starts_at.desc().nulls_last(),
            projection.created_at.desc(),
            projection.id.desc(),
        )
    else:
        page_stmt = page_stmt.order_by(
            projection.created_at.desc(),
            projection.id.desc(),
        )

    rows = list((await db_session.execute(page_stmt.limit(limit + 1))).all())
    has_more = len(rows) > limit
    if has_more:
        rows = rows[:limit]

    media_descriptors = await load_media_descriptors(
        db_session,
        tuple(
            asset_id
            for projection_row, _current_status in rows
            for asset_id in (
                projection_row.banner_asset_id,
                projection_row.organizer_avatar_asset_id,
            )
        ),
    )
    serialized = [
        serialize_tournament_card(
            projection_row,
            projection_row.organizer_display_name,
            int(projection_row.participant_count),
            cover_media=media_descriptors.get(projection_row.banner_asset_id)
            if projection_row.banner_asset_id
            else None,
            organizer_avatar_media=media_descriptors.get(
                projection_row.organizer_avatar_asset_id
            )
            if projection_row.organizer_avatar_asset_id
            else None,
            current_user_participant_status=current_status,
        )
        for projection_row, current_status in rows
    ]
    next_cursor = (
        encode_tournament_cursor(rows[-1][0], sort_key=sort_key)
        if has_more and rows
        else None
    )
    _set_tournament_list_headers(
        response,
        limit=limit,
        has_more=has_more,
        next_cursor=next_cursor,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return serialized


@router.post("", response_model=TournamentResponse, status_code=status.HTTP_201_CREATED)
async def create_tournament(
    payload: TournamentCreateRequest,
    request: Request,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentResponse:
    """Create a tournament and its initial invite under strict code rules.

    A supplied code is validated before idempotency, allowance, tournament or
    invite persistence. Invalid raw credentials receive the generic API error
    below; the value is never included in the response.
    """

    requested_invite_code = None
    if payload.invite_code is not None:
        requested_invite_code = normalize_strict_invite_code(payload.invite_code)
        if requested_invite_code is None:
            # Validate before idempotency, quota, resource or invite writes.
            # Do not include the credential in the error response.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invite code must contain 10-24 ASCII letters or digits.",
            )
    try:
        ensure_supported_tournament_format(payload.format_slug)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    ensure_tournament_schedule_is_future(payload, now=auth_session.now)
    idempotency = await reserve_mutation_idempotency(
        db_session,
        actor_user_id=auth_session.user.id,
        scope="tournament.create",
        key=request_idempotency_key(request),
        request_fingerprint=mutation_payload_fingerprint(
            payload.model_dump(
                mode="json",
                exclude={"ends_on", "semifinal_format"} - payload.model_fields_set,
            )
        ),
    )
    if idempotency is not None and idempotency.replay:
        resource_id = idempotency.record.resource_id
        if resource_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The idempotent request completed without a resource reference.",
            )
        existing_tournament = await db_session.scalar(
            select(Tournament).where(Tournament.id == resource_id)
        )
        if existing_tournament is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The resource for this Idempotency-Key no longer exists.",
            )
        return serialize_tournament(
            existing_tournament,
            auth_session.user.display_name,
            await participant_count_for_tournament(
                db_session, tournament_id=existing_tournament.id
            ),
        )

    normalized_name = await lock_tournament_name(db_session, name=payload.name)
    if await public_tournament_name_exists(
        db_session,
        normalized_name=normalized_name,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Турнир с таким публичным названием уже существует.",
        )
    creation_allowance_source = "admin_public"
    creation_allowance_remaining: int | None = None
    if payload.visibility == "invite_only" or not auth_session_has_admin_role(auth_session):
        creation_allowance_source, creation_allowance_remaining = await consume_tournament_creation_allowance(
            db_session,
            organizer_user_id=auth_session.user.id,
            visibility=payload.visibility,
            now=auth_session.now,
        )

    allowed_ranks = list(normalize_tournament_allowed_ranks(payload.allowed_ranks))
    try:
        requested_teams_count = normalize_requested_teams_count(payload.teams_count)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    slug = await unique_slug_from_name(db_session, Tournament, payload.name)
    has_automation_schedule = payload.ready_check_starts_at is not None
    tournament = Tournament(
        slug=slug,
        name=payload.name.strip(),
        description=(payload.description or "").strip() or None,
        cover_url=(payload.cover_url or "").strip() or DEFAULT_TOURNAMENT_COVER_URL,
        visibility=payload.visibility,
        status="registration_open" if has_automation_schedule and (
            payload.registration_starts_at is None
            or payload.registration_starts_at <= auth_session.now
        ) else "registration_closed",
        format_slug=payload.format_slug,
        allowed_ranks=allowed_ranks,
        max_participants=payload.max_participants,
        registration_starts_at=payload.registration_starts_at,
        registration_closes_at=payload.registration_closes_at,
        ready_check_starts_at=payload.ready_check_starts_at,
        ready_check_ends_at=payload.ready_check_ends_at,
        captain_selection_starts_at=payload.captain_selection_starts_at,
        starts_at=payload.starts_at,
        ends_on=payload.effective_ends_on,
        match_format=payload.match_format,
        semifinal_format=payload.semifinal_format,
        final_format=payload.final_format,
        captain_response_deadline_minutes=payload.captain_response_deadline_minutes,
        teams_count=requested_teams_count,
        organizer_user_id=auth_session.user.id,
    )
    db_session.add(tournament)
    try:
        await db_session.flush()
    except IntegrityError as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Турнир с таким публичным названием уже существует.",
        ) from exc
    bind_mutation_idempotency_resource(idempotency, tournament.id)
    invite_code = requested_invite_code or await generate_unique_invite_code(db_session)
    if not await invite_code_is_available(db_session, invite_code):
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invite code is already taken.",
        )
    invite = TournamentInvite(
        tournament_id=tournament.id,
        code=invite_code,
        note="Automatic invite code",
        max_uses=min(payload.max_participants or 99_999, 99_999),
        use_count=0,
        expires_at=None,
        created_by_user_id=auth_session.user.id,
    )
    db_session.add(invite)
    try:
        await db_session.flush()
    except IntegrityError as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invite code is already taken.",
        ) from exc
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.create",
        subject_type="tournament",
        subject_id=tournament.id,
        payload={
            "name": tournament.name,
            "slug": tournament.slug,
            "cover_url": tournament.cover_url,
            "visibility": tournament.visibility,
            "format_slug": tournament.format_slug,
            "allowed_ranks": list(tournament.allowed_ranks or []),
            "max_participants": tournament.max_participants,
            "registration_starts_at": tournament.registration_starts_at.isoformat()
            if tournament.registration_starts_at is not None
            else None,
            "registration_closes_at": tournament.registration_closes_at.isoformat()
            if tournament.registration_closes_at is not None
            else None,
            "ready_check_starts_at": tournament.ready_check_starts_at.isoformat()
            if tournament.ready_check_starts_at is not None
            else None,
            "ready_check_ends_at": tournament.ready_check_ends_at.isoformat()
            if tournament.ready_check_ends_at is not None
            else None,
            "captain_selection_starts_at": tournament.captain_selection_starts_at.isoformat()
            if tournament.captain_selection_starts_at is not None
            else None,
            "starts_at": tournament.starts_at.isoformat()
            if tournament.starts_at is not None
            else None,
            "ends_on": tournament.ends_on.isoformat() if tournament.ends_on else None,
            "match_format": tournament.match_format,
            "semifinal_format": tournament.semifinal_format or tournament.match_format,
            "final_format": tournament.final_format,
            "captain_response_deadline_minutes": tournament.captain_response_deadline_minutes,
            "teams_count": tournament.teams_count,
            "automatic_invite_id": invite.id if invite is not None else None,
            "creation_allowance_source": creation_allowance_source,
            "creation_allowance_remaining": creation_allowance_remaining,
        },
    )
    await db_session.commit()
    await delete_user_account_read_model(auth_session.user.id)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    await db_session.refresh(tournament)
    return serialize_tournament(tournament, auth_session.user.display_name, 0)


@router.get("/invites/suggest-code", response_model=TournamentInviteCodeAvailabilityResponse)
async def suggest_tournament_invite_code(
    request: Request,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentInviteCodeAvailabilityResponse:
    await check_invite_rate_limit(
        request,
        user_id=auth_session.user.id,
        operation="lookup",
    )
    return TournamentInviteCodeAvailabilityResponse(
        code=await generate_unique_invite_code(db_session),
        available=True,
    )


@router.get("/invites/code-status", response_model=TournamentInviteCodeAvailabilityResponse)
async def get_tournament_invite_code_status(
    request: Request,
    code: str = Query(
        description="Exactly 10-24 ASCII alphanumeric characters; canonicalized uppercase.",
        json_schema_extra={
            "minLength": 10,
            "maxLength": 24,
            "pattern": r"^[A-Za-z0-9]+$",
        },
    ),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentInviteCodeAvailabilityResponse:
    """Return availability for one canonical, strictly formatted code."""

    await check_invite_rate_limit(
        request,
        user_id=auth_session.user.id,
        operation="lookup",
    )
    normalized_code = strict_invite_code_query(request, parameter_name="code")
    if normalized_code is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="code must contain 10-24 ASCII letters or digits.",
        )
    return TournamentInviteCodeAvailabilityResponse(
        code=normalized_code,
        available=await invite_code_is_available(db_session, normalized_code),
    )


@router.post(
    "/{slug}/cover",
    response_model=MediaAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
)
@router.post(
    "/{slug}/banner",
    response_model=MediaAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_tournament_banner(
    slug: str,
    request: Request,
    file: UploadFile = File(...),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> MediaAcceptedResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_manager(auth_session, tournament)
    try:
        await check_media_upload_rate_limit(
            request,
            user_id=auth_session.user.id,
            upload_bytes=upload_size_hint(request, file),
        )
        service = api_media_service(db_session)

        async def audit_acceptance(
            staged: StagedSource,
            superseded_asset_ids: tuple[str, ...],
        ) -> None:
            await write_audit_log(
                db_session,
                actor_user_id=auth_session.user.id,
                action="tournament.banner.upload.accepted",
                subject_type="tournament",
                subject_id=tournament.id,
                payload={
                    "asset_id": staged.asset_id,
                    "tournament_slug": tournament.slug,
                    "content_type": staged.mime_type,
                    "size": staged.byte_size,
                    "superseded_asset_ids": list(superseded_asset_ids),
                },
            )

        accepted = await service.accept_upload(
            chunks=upload_file_chunks(file),
            declared_mime=file.content_type,
            purpose="tournament_banner",
            tournament_id=tournament.id,
            enqueue=enqueue_media_asset,
            before_commit=audit_acceptance,
        )
    except MediaError as exc:
        raise_media_http_error(exc)
    finally:
        await file.close()
    return accepted_media_response(accepted)


@router.delete(
    "/{slug}/cover",
    response_model=MediaDeleteAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
)
@router.delete(
    "/{slug}/banner",
    response_model=MediaDeleteAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def delete_tournament_banner(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> MediaDeleteAcceptedResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_manager(auth_session, tournament)
    service = api_media_service(db_session)

    async def audit_unlink(asset_id: str | None) -> None:
        await write_audit_log(
            db_session,
            actor_user_id=auth_session.user.id,
            action="tournament.banner.delete.accepted",
            subject_type="tournament",
            subject_id=tournament.id,
            payload={"asset_id": asset_id, "tournament_slug": tournament.slug},
        )

    asset_id = await service.unlink_active(
        purpose="tournament_banner",
        owner_id=tournament.id,
        before_commit=audit_unlink,
    )
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    return MediaDeleteAcceptedResponse(
        asset_id=asset_id,
        status="cleanup_pending" if asset_id else "deleted",
    )


@router.post(
    "/invites/claim",
    response_model=TournamentInviteRedeemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(enforce_tournament_participant_policy)],
)
async def redeem_tournament_invite(
    payload: TournamentInviteClaimRequest,
    request: Request,
    auth_session=Depends(get_optional_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentInviteRedeemResponse:
    """Return invite metadata without claiming access or consuming a use.

    The POST shape is retained for compatibility with existing clients. It is
    a read-only body-code lookup; bearer authorization remains limited to the
    explicit tournament GET surfaces.
    """

    await check_invite_rate_limit(request, user_id=auth_session.user.id if auth_session else "anonymous", operation="claim")
    code = normalize_invite_code(payload.code)
    row = (
        await db_session.execute(
            tournament_with_counts_stmt()
            .join(TournamentInvite, TournamentInvite.tournament_id == Tournament.id)
            .where(TournamentInvite.code == code)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite code was not found.")
    (
        tournament,
        organizer_display_name,
        organizer_avatar_asset_id,
        participant_count,
        locked_roster_count,
    ) = row
    invite = await db_session.scalar(
        select(TournamentInvite).where(
            TournamentInvite.tournament_id == tournament.id,
            TournamentInvite.code == code,
        )
    )
    if invite is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite code was not found.")

    if auth_session is None:
        now = datetime.now(UTC)
        if invite.revoked_at is not None or (invite.expires_at is not None and invite.expires_at <= now):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite code was not found.")
        cover_media, organizer_avatar_media = await tournament_media_descriptors(
            db_session,
            tournament,
            organizer_avatar_asset_id=organizer_avatar_asset_id,
        )
        return TournamentInviteRedeemResponse(
            tournament=serialize_tournament(
                tournament,
                organizer_display_name,
                int(participant_count),
                cover_media=cover_media,
                organizer_avatar_media=organizer_avatar_media,
                has_locked_deadlock_roster=bool(int(locked_roster_count)),
                invite_code=invite.code,
            ),
            invite=serialize_invite(tournament, invite, now=datetime.now(UTC)),
        )

    participant = await participant_for_user(
        db_session,
        tournament_id=tournament.id,
        user_id=auth_session.user.id,
    )
    now = auth_session.now
    if invite.revoked_at is not None or (invite.expires_at is not None and invite.expires_at <= now):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite code was not found.")
    cover_media, organizer_avatar_media = await tournament_media_descriptors(
        db_session,
        tournament,
        organizer_avatar_asset_id=organizer_avatar_asset_id,
    )
    return TournamentInviteRedeemResponse(
        tournament=serialize_tournament(
            tournament,
            organizer_display_name,
            int(participant_count),
            cover_media=cover_media,
            organizer_avatar_media=organizer_avatar_media,
            has_locked_deadlock_roster=bool(int(locked_roster_count)),
            current_user_participant_status=participant.status if participant is not None else None,
            invite_code=invite.code,
        ),
        participant=serialize_participant(participant, auth_session.user.display_name)
        if participant is not None
        else None,
        invite=serialize_invite(tournament, invite, now=datetime.now(UTC)),
    )


@router.patch("/{slug}/status", response_model=TournamentResponse)
async def update_tournament_status(
    slug: str,
    payload: TournamentStatusUpdateRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    if tournament.admin_test_fixture:
        ensure_tournament_manager(auth_session, tournament)
    else:
        ensure_tournament_organizer(auth_session, tournament)
    try:
        transition = await transition_tournament_status(
            db_session,
            tournament_id=tournament.id,
            next_status=payload.status,
            now=auth_session.now,
            actor_user_id=auth_session.user.id,
            audit_action="tournament.status.update",
        )
    except TournamentStatusTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except TournamentCompletionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    tournament = transition.tournament
    await db_session.commit()
    invalidate_tournament_runtime_caches(tournament.id)
    await _refresh_tournament_read_models_after_commit(
        tournament.id,
        "workspace_detail",
        "bracket_summary",
        "bracket_full",
    )
    await db_session.refresh(tournament)
    cover_media, organizer_avatar_media = await tournament_media_descriptors(
        db_session,
        tournament,
    )
    return serialize_tournament(
        tournament,
        auth_session.user.display_name,
        await participant_count_for_tournament(db_session, tournament.id),
        cover_media=cover_media,
        organizer_avatar_media=organizer_avatar_media,
        has_locked_deadlock_roster=transition.has_locked_deadlock_roster,
    )


@router.get(
    "/{slug}/participants",
    response_model=list[TournamentParticipantResponse],
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def list_tournament_participants(
    slug: str,
    response: Response,
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(
        default=PARTICIPANT_LIST_DEFAULT_LIMIT,
        ge=1,
        le=PARTICIPANT_LIST_MAX_LIMIT,
    ),
    offset: int = Query(default=0, ge=0),
    invite_code: str | None = Query(
        default=None,
        min_length=10,
        max_length=24,
        pattern=r"^[A-Za-z0-9]+$",
    ),
    auth_session=Depends(get_optional_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[TournamentParticipantResponse]:
    tournament = await get_tournament_or_404(db_session, slug)
    has_participant_record = False
    if auth_session is not None:
        has_participant_record = (
            await participant_for_user(
                db_session,
                tournament_id=tournament.id,
                user_id=auth_session.user.id,
            )
        ) is not None
    ensure_tournament_workspace_visible(
        tournament,
        auth_session=auth_session,
        has_participant_record=has_participant_record,
        has_valid_invite_code=await valid_invite_code_for_tournament(
            db_session, tournament=tournament, invite_code=invite_code
        ),
    )

    serialized, total, _ = await tournament_participant_page(
        db_session,
        tournament_id=tournament.id,
        search=search,
        limit=limit,
        offset=offset,
    )
    set_pagination_headers(
        response,
        total=total,
        limit=limit,
        offset=offset,
        returned=len(serialized),
    )
    return serialized


@router.post(
    "/{slug}/participants/manage",
    response_model=TournamentParticipantResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(serialize_tournament_write_invariants)],
)
async def organizer_add_participant(
    slug: str,
    payload: TournamentParticipantManageRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentParticipantResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_organizer_can_manage_participants(tournament.status)
        ensure_deadlock_registration_changes_allowed(
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    user_email = payload.user_email.lower()
    target_user = await db_session.scalar(select(User).where(User.email == user_email))
    if target_user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User with this email was not found.",
        )

    try:
        target_user = await lock_user_for_participation(
            db_session,
            user_id=target_user.id,
        )
    except TournamentParticipationBanned as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    await ensure_no_existing_participant(
        db_session,
        tournament_id=tournament.id,
        user_id=target_user.id,
    )
    team_name = normalized_team_name(payload.entry_type, payload.team_name)
    await ensure_participant_join_limits(
        db_session,
        tournament=tournament,
        user_id=target_user.id,
    )
    try:
        participant = await _insert_participant_for_locked_user(
            db_session,
            tournament=tournament,
            user=target_user,
            entry_type=payload.entry_type,
            team_name=team_name,
        )
    except TournamentParticipationBanned as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.participant.manage_add",
        subject_type="tournament_participant",
        subject_id=participant.id,
        payload={
            "tournament_slug": tournament.slug,
            "user_id": target_user.id,
            "user_email": target_user.email,
            "entry_type": participant.entry_type,
        },
    )
    tournament.updated_at = auth_session.now
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    await db_session.refresh(participant)
    return serialize_participant(participant, target_user.display_name)


@router.delete(
    "/{slug}/participants/{participant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(serialize_tournament_write_invariants)],
)
async def organizer_remove_participant(
    slug: str,
    participant_id: str,
    response: Response,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_organizer_can_moderate_participants(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    participant = await get_participant_or_404(
        db_session,
        tournament_id=tournament.id,
        participant_id=participant_id,
    )
    # The Tournament row is held by the write dependency. This exclusion does
    # not need the User lock, so it can prune a vote whose request holds that
    # row while an active vote is completing.
    previous_status = participant.status
    try:
        participant.status = transition_participant_status(
            participant.status,
            "disqualified",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    participant.moderation_note = "Removed by organizer."
    participant.moderated_at = auth_session.now
    participant.moderated_by_user_id = auth_session.user.id
    if (
        is_solo_tournament_format(tournament.format_slug)
        and not participant_status_is_inactive(previous_status)
    ):
        await prune_participant_from_active_ready_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
            participant_status=participant.status,
        )
        await prune_participant_from_active_captain_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
            participant_status=participant.status,
        )
        await release_participant_slot(db_session, participant_id=participant.id)
        await release_active_commitments(
            db_session,
            tournament_id=tournament.id,
            user_ids=[participant.user_id],
            released_at=auth_session.now,
            release_reason="participant_disqualified",
        )

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.participant.manage_remove",
        subject_type="tournament_participant",
        subject_id=participant.id,
        payload={
            "tournament_slug": tournament.slug,
            "user_id": participant.user_id,
            "from_status": previous_status,
            "to_status": participant.status,
            "retained_record": True,
        },
    )
    tournament.updated_at = auth_session.now
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.patch(
    "/{slug}/participants/{participant_id}/moderation",
    response_model=TournamentParticipantResponse,
    dependencies=[Depends(serialize_tournament_write_invariants)],
)
async def organizer_moderate_participant(
    slug: str,
    participant_id: str,
    payload: TournamentParticipantModerationRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentParticipantResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_organizer_can_moderate_participants(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    participant = await get_participant_or_404(
        db_session,
        tournament_id=tournament.id,
        participant_id=participant_id,
    )
    previous_status = participant.status
    previous_note = participant.moderation_note
    next_note = (payload.moderation_note or "").strip() or None

    restoring_inactive_participant = (
        participant_status_is_inactive(previous_status)
        and not participant_status_is_inactive(payload.status)
    )

    # Tournament is already locked. Only status commands that leave or restore
    # active eligibility need the secondary User lock. Inactive transitions
    # serialize with a global ban through Tournament and must remain able to
    # prune a vote that is currently holding the voter's User row.
    if not participant_status_is_inactive(payload.status):
        target_user = await db_session.scalar(
            select(User)
            .where(User.id == participant.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if target_user is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
        if user_is_tournament_banned(target_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account is not eligible to participate in tournaments.",
            )

    if restoring_inactive_participant:
        try:
            ensure_participant_restoration_allowed(
                tournament_status=tournament.status,
                has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                    db_session,
                    tournament=tournament,
                ),
                has_matches=(
                    await db_session.scalar(
                        select(TournamentMatch.id)
                        .where(TournamentMatch.tournament_id == tournament.id)
                        .limit(1)
                    )
                )
                is not None,
            )
        except TournamentWorkflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        try:
            await claim_slot_for_existing_participant(
                db_session,
                tournament_id=tournament.id,
                participant=participant,
                max_participants=tournament.max_participants,
                claimed_at=auth_session.now,
            )
        except TournamentWorkflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    try:
        participant.status = transition_participant_status(participant.status, payload.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    if participant.status == previous_status and next_note == previous_note:
        return serialize_participant(
            participant,
            await participant_display_name_for_user(db_session, participant.user_id),
        )

    participant.moderation_note = next_note
    participant.moderated_at = auth_session.now
    participant.moderated_by_user_id = auth_session.user.id
    if (
        is_solo_tournament_format(tournament.format_slug)
        and participant_status_is_inactive(participant.status)
        and not participant_status_is_inactive(previous_status)
    ):
        await prune_participant_from_active_ready_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
            participant_status=participant.status,
        )
        await prune_participant_from_active_captain_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
            participant_status=participant.status,
        )
        await release_participant_slot(db_session, participant_id=participant.id)
        await release_active_commitments(
            db_session,
            tournament_id=tournament.id,
            user_ids=[participant.user_id],
            released_at=auth_session.now,
            release_reason=f"participant_{participant.status}",
        )

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.participant.moderate",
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
    tournament.updated_at = auth_session.now
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    await db_session.refresh(participant)
    return serialize_participant(
        participant,
        await participant_display_name_for_user(db_session, participant.user_id),
    )


@router.get(
    "/{slug}/invites",
    response_model=list[TournamentInviteResponse],
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def list_tournament_invites(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[TournamentInviteResponse]:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_organizer(auth_session, tournament)

    rows = await db_session.scalars(
        select(TournamentInvite)
        .where(TournamentInvite.tournament_id == tournament.id)
        .order_by(TournamentInvite.created_at.desc())
    )
    now = datetime.now(UTC)
    return [serialize_invite(tournament, invite, now=now) for invite in rows]


@router.post("/{slug}/invites", response_model=TournamentInviteResponse, status_code=status.HTTP_201_CREATED)
async def create_tournament_invite(
    slug: str,
    payload: TournamentInviteCreateRequest,
    request: Request,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentInviteResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_organizer(auth_session, tournament)
    idempotency = await reserve_mutation_idempotency(
        db_session,
        actor_user_id=auth_session.user.id,
        scope=f"tournament.invite.create:{tournament.id}",
        key=request_idempotency_key(request),
        request_fingerprint=mutation_payload_fingerprint(
            {
                "tournament_id": tournament.id,
                "payload": payload.model_dump(mode="json"),
            }
        ),
    )
    if idempotency is not None and idempotency.replay:
        resource_id = idempotency.record.resource_id
        if resource_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The idempotent request completed without a resource reference.",
            )
        existing_invite = await db_session.scalar(
            select(TournamentInvite).where(
                TournamentInvite.id == resource_id,
                TournamentInvite.tournament_id == tournament.id,
            )
        )
        if existing_invite is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The resource for this Idempotency-Key no longer exists.",
            )
        return serialize_invite(tournament, existing_invite, now=datetime.now(UTC))

    await check_invite_rate_limit(
        request,
        user_id=auth_session.user.id,
        operation="manage",
    )
    try:
        ensure_organizer_can_manage_participants(tournament.status)
        ensure_deadlock_registration_changes_allowed(
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    invite = TournamentInvite(
        tournament_id=tournament.id,
        code=await generate_unique_invite_code(db_session),
        note=(payload.note or "").strip() or None,
        max_uses=payload.max_uses,
        use_count=0,
        expires_at=payload.expires_at,
        created_by_user_id=auth_session.user.id,
    )
    db_session.add(invite)
    await db_session.flush()
    bind_mutation_idempotency_resource(idempotency, invite.id)
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.invite.create",
        subject_type="tournament_invite",
        subject_id=invite.id,
        payload={
            "tournament_slug": tournament.slug,
            "code_length": len(invite.code),
            "max_uses": invite.max_uses,
        },
    )
    await db_session.commit()
    await db_session.refresh(invite)
    return serialize_invite(tournament, invite, now=datetime.now(UTC))


@router.delete(
    "/{slug}/invites/{invite_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(serialize_tournament_write_invariants)],
)
async def revoke_tournament_invite(
    slug: str,
    invite_id: str,
    response: Response,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_tournament_organizer(auth_session, tournament)
    invite = await get_invite_or_404(
        db_session,
        tournament_id=tournament.id,
        invite_id=invite_id,
    )

    if invite.revoked_at is None:
        invite.revoked_at = auth_session.now
        await write_audit_log(
            db_session,
            actor_user_id=auth_session.user.id,
            action="tournament.invite.revoke",
            subject_type="tournament_invite",
            subject_id=invite.id,
            payload={
                "tournament_slug": tournament.slug,
                "code_length": len(invite.code),
            },
        )
        await db_session.commit()

    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get(
    "/{slug}/matches",
    response_model=list[TournamentMatchResponse],
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def list_tournament_matches(
    slug: str,
    invite_code: str | None = Query(
        default=None,
        min_length=10,
        max_length=24,
        pattern=r"^[A-Za-z0-9]+$",
    ),
    auth_session=Depends(get_optional_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[TournamentMatchResponse]:
    tournament = await get_tournament_or_404(db_session, slug)
    has_participant_record = False
    if auth_session is not None:
        has_participant_record = (
            await participant_for_user(
                db_session,
                tournament_id=tournament.id,
                user_id=auth_session.user.id,
            )
        ) is not None
    ensure_tournament_workspace_visible(
        tournament,
        auth_session=auth_session,
        has_participant_record=has_participant_record,
        has_valid_invite_code=await valid_invite_code_for_tournament(
            db_session, tournament=tournament, invite_code=invite_code
        ),
    )
    rows = await tournament_matches_in_order(db_session, tournament_id=tournament.id)
    if not rows:
        return []
    latest_round_number = rows[-1].round_number
    return [
        serialize_match(
            match,
            tournament_status=tournament.status,
            latest_round_number=latest_round_number,
        )
        for match in rows
    ]


_ViewerResponse = TypeVar("_ViewerResponse")


async def _read_tournament_view(
    render: Callable[..., Awaitable[_ViewerResponse]],
    *,
    request: Request,
    db_session: AsyncSession,
    auth_session,
    **params,
) -> _ViewerResponse:
    """Retry an interrupted fill once before using a private read snapshot.

    The route dependency already checked syntax and charged any bearer
    attempt. Each render checks current visibility, membership and invite
    validity before evaluating validators or sharing structural bytes.
    """
    for attempt in range(2):
        try:
            return await render(
                request=request, db_session=db_session, auth_session=auth_session,
                use_read_model_cache=True, **params,
            )
        except TournamentViewChanged:
            # Close the transaction and expunge the previous ORM identities,
            # including any revoked invite or now-inactive membership.
            await release_db_connection(db_session)
            await checkout_db_connection(db_session)
            if attempt == 1:
                # Set isolation before even the optional session lookup.
                # One snapshot covers access, validators and the whole graph
                # without blocking scorers or publishing possibly older data.
                await db_session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
            auth_session = await get_optional_authenticated_session(request, db_session)
    return await render(
        request=request, db_session=db_session, auth_session=auth_session,
        use_read_model_cache=False, **params,
    )


def _viewer_has_membership(tournament, auth_session, participant_record) -> bool:
    return (
        auth_session is not None
        and participant_record is not None
        and private_tournament_read_membership_is_active(
            visibility=tournament.visibility,
            organizer_user_id=tournament.organizer_user_id,
            user_id=auth_session.user.id,
            participant_status=participant_record.status,
        )
    )


@router.get(
    "/{slug}/bracket",
    response_model=TournamentBracketResponse,
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def get_tournament_bracket(
    slug: str,
    request: Request,
    response: Response,
    auth_session=Depends(get_optional_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
    teams_view: Literal["full", "summary"] = Query(default="full"),
    team_id: Annotated[str | None, Query(min_length=1, max_length=20)] = None,
    invite_code: str | None = Query(
        default=None,
        min_length=10,
        max_length=24,
        pattern=r"^[A-Za-z0-9]+$",
    ),
) -> TournamentBracketResponse | Response:
    """Return a bracket only after current access and bearer checks complete.

    The conditional ETag is deliberately evaluated after visibility and exact
    invite validation so revocation cannot be bypassed by a cached validator.
    """

    return await _read_tournament_view(
        _render_tournament_bracket,
        slug=slug,
        request=request,
        response=response,
        auth_session=auth_session,
        db_session=db_session,
        teams_view=teams_view,
        team_id=team_id,
        invite_code=invite_code,
    )


async def _render_tournament_bracket(
    *,
    slug: str,
    request: Request,
    response: Response,
    auth_session,
    db_session: AsyncSession,
    teams_view: Literal["full", "summary"],
    team_id: str | None,
    invite_code: str | None,
    use_read_model_cache: bool,
) -> TournamentBracketResponse | Response:
    if team_id is not None and auth_session is not None:
        # A cached optional session can carry old roles. A selected roster
        # follows the same current authority as a tournament player card.
        auth_session = await load_tournament_read_session(request, db_session)
    tournament = await get_tournament_or_404(db_session, slug)
    # The dependency rejects inactive retained members and validates bearer
    # syntax/rate limits, but it deliberately lets an authenticated outsider
    # reach the handler. Complete the current request's exact permission check
    # before constructing or comparing any conditional response. Otherwise an
    # outsider with a cached ETag (including ``If-None-Match: *``) could retain
    # a private bracket body after invite revocation.
    has_participant_record = False
    if (
        auth_session is not None
        and (tournament.visibility == "invite_only" or team_id is not None)
        and auth_session.user.id != tournament.organizer_user_id
        and not auth_session_has_admin_role(auth_session)
    ):
        participant_record = await participant_for_user(
            db_session,
            tournament_id=tournament.id,
            user_id=auth_session.user.id,
        )
        has_participant_record = (
            participant_record is not None and participant_record.status in ACTIVE_PARTICIPANT_STATUSES
        )
    has_valid_invite_code = await valid_invite_code_for_tournament(
        db_session,
        tournament=tournament,
        invite_code=invite_code,
    )
    ensure_tournament_summary_visible(
        tournament, auth_session, has_valid_invite_code=has_valid_invite_code,
    )
    ensure_tournament_workspace_visible(
        tournament,
        auth_session=auth_session,
        has_participant_record=has_participant_record,
        has_valid_invite_code=has_valid_invite_code,
    )

    if team_id is not None and teams_view != "full":
        raise HTTPException(status_code=422, detail="A team selection requires teams_view=full.")

    # The shared bracket validator covers structural data. An authenticated
    # selection can change with live gameplay or access at the same revision.
    etag = _representation_etag(
        "bracket",
        tournament.id,
        tournament.updated_at,
        tournament.bracket_revision,
        teams_view,
    )
    encoding = "identity"
    if team_id is not None:
        etag = _representation_etag(etag, "team", team_id)
    if teams_view == "summary":
        encoding = summary_encoding(request)
        # Identity and gzip have the same structural validator but distinct
        # wire bytes. A conditional request still skips graph construction.
        etag = f"W/{etag}"
    personalized = team_id is not None and auth_session is not None
    if not personalized:
        not_modified = _not_modified(request, etag=etag)
        if not_modified is not None:
            return not_modified
    bracket = await build_tournament_bracket_response(
        db_session,
        tournament=tournament,
        auth_session=auth_session,
        has_participant_record=has_participant_record,
        has_valid_invite_code=has_valid_invite_code,
        include_team_members=teams_view == "full",
        team_key=team_id,
        use_read_model_cache=use_read_model_cache,
    )
    if personalized:
        payload = bracket.model_dump_json()
        etag = _representation_etag(etag, payload)
        not_modified = _not_modified(request, etag=etag)
        if not_modified is not None:
            return not_modified
        return Response(content=payload, media_type="application/json", headers=_conditional_headers(etag))
    if encoding != "identity":
        return encoded_bracket_summary(
            bracket,
            encoding=encoding,
            headers=_conditional_headers(etag),
            public=tournament.visibility == "public",
        )
    response.headers.update(_conditional_headers(etag))
    return bracket


@router.post(
    "/{slug}/matches/seed-opening-round",
    response_model=list[TournamentMatchResponse],
    status_code=status.HTTP_201_CREATED,
)
async def seed_deadlock_opening_round_matches(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[TournamentMatchResponse]:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    ensure_deadlock_tournament_format(tournament)
    has_locked_deadlock_roster = await tournament_has_locked_deadlock_roster(
        db_session,
        tournament=tournament,
    )
    try:
        ensure_match_admin_actions_allowed(tournament.status)
        ensure_deadlock_match_staging_allowed(
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=has_locked_deadlock_roster,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    existing_match_count = await db_session.scalar(
        select(func.count()).select_from(TournamentMatch).where(TournamentMatch.tournament_id == tournament.id)
    )
    if existing_match_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Matches already exist for this tournament. Seed the bracket only before any manual staging.",
        )

    locked_run = await deadlock_locked_auto_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    if locked_run is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Lock a Deadlock roster before seeding the opening round.",
        )

    try:
        created_matches, opening_matches = await create_full_bracket_graph(
            db_session,
            tournament=tournament,
            locked_run=locked_run,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.seed_opening_round",
        subject_type="tournament",
        subject_id=tournament.id,
        payload={
            "tournament_slug": tournament.slug,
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
    await _commit_bracket_change(db_session, tournament)
    latest_round_number = max(match.round_number for match in created_matches)
    response = [
        serialize_match(
            match,
            tournament_status=tournament.status,
            latest_round_number=latest_round_number,
        )
        for match in opening_matches
    ]
    return response


@router.post(
    "/{slug}/matches/seed-next-round",
    response_model=list[TournamentMatchResponse],
    status_code=status.HTTP_201_CREATED,
)
async def seed_next_round_matches(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> list[TournamentMatchResponse]:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)

    if tournament.status in {"completed", "cancelled"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Bracket progression is unavailable after the tournament is completed or cancelled.",
        )

    match_rows = (
        await db_session.scalars(
            select(TournamentMatch)
            .where(TournamentMatch.tournament_id == tournament.id)
            .order_by(
                TournamentMatch.round_number.asc(),
                TournamentMatch.sequence_number.asc(),
                TournamentMatch.created_at.asc(),
            )
        )
    ).all()
    if not match_rows:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Create or seed the opening round before generating the next round.",
        )

    rounds = sorted({match.round_number for match in match_rows})
    source_round_number = None
    for round_number in rounds:
        round_matches = [
            match for match in match_rows if match.round_number == round_number
        ]
        if len(round_matches) > 1 and all(
            match.status == "completed" for match in round_matches
        ):
            source_round_number = round_number
    if source_round_number is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Complete every match in the current round before advancing the bracket.",
        )

    winner_labels: list[str] = []
    source_round_matches = [
        match
        for match in match_rows
        if match.round_number == source_round_number
    ]
    for match in source_round_matches:
        winner_label = winner_label_for_match(match)
        if winner_label is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Winner labels are missing for one or more completed matches in round {source_round_number}.",
            )
        winner_labels.append(winner_label)

    existing_next_round = [
        match
        for match in match_rows
        if match.round_number == source_round_number + 1
    ]
    if existing_next_round:
        return [
            serialize_match(
                match,
                tournament_status=tournament.status,
                latest_round_number=max(rounds),
            )
            for match in existing_next_round
        ]

    try:
        next_round_drafts = build_next_round_matches(
            source_round_number,
            winner_labels,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    created_matches: list[TournamentMatch] = []
    for index, draft in enumerate(next_round_drafts):
        home_source = source_round_matches[index * 2]
        away_source = source_round_matches[index * 2 + 1]
        match = TournamentMatch(
            tournament_id=tournament.id,
            title=draft.title,
            round_number=draft.round_number,
            sequence_number=draft.sequence_number,
            home_label=draft.home_label,
            away_label=draft.away_label,
            home_team_id=home_source.winner_team_id,
            away_team_id=away_source.winner_team_id,
            home_source_match_id=home_source.id,
            away_source_match_id=away_source.id,
            status="scheduled",
        )
        db_session.add(match)
        created_matches.append(match)

    try:
        await db_session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A next-round match already exists for one of the generated bracket slots.",
        ) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.seed_next_round",
        subject_type="tournament",
        subject_id=tournament.id,
        payload={
            "tournament_slug": tournament.slug,
            "source_round_number": source_round_number,
            "match_count": len(created_matches),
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
    advance_revision(tournament)
    await _commit_bracket_change(db_session, tournament)
    latest_round_number = max(match.round_number for match in created_matches)
    response = [
        serialize_match(
            match,
            tournament_status=tournament.status,
            latest_round_number=latest_round_number,
        )
        for match in created_matches
    ]
    return response


@router.post("/{slug}/matches", response_model=TournamentMatchResponse, status_code=status.HTTP_201_CREATED)
async def create_tournament_match(
    slug: str,
    payload: TournamentMatchCreateRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentMatchResponse:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    has_locked_deadlock_roster = await tournament_has_locked_deadlock_roster(
        db_session,
        tournament=tournament,
    )

    try:
        ensure_deadlock_match_staging_allowed(
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=has_locked_deadlock_roster,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if tournament.status in {"completed", "cancelled"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Matches cannot be added after the tournament is completed or cancelled.",
        )

    existing = (await db_session.execute(
        select(TournamentMatch.round_number, TournamentMatch.status, TournamentMatch.round_scheduled_at)
        .where(TournamentMatch.tournament_id == tournament.id)
    )).all()
    existing_match_states = tuple(
        ExistingBracketMatchState(round_number=row.round_number, status=row.status)
        for row in existing
    )
    round_time = next(
        (row.round_scheduled_at for row in existing if row.round_number == payload.round_number), None,
    )
    try:
        ensure_match_round_staging_allowed(
            payload.round_number,
            existing_match_states,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    home_label = payload.home_label.strip()
    away_label = payload.away_label.strip()
    ensure_distinct_match_sides(home_label, away_label)
    locked_run = await deadlock_locked_auto_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    locked_team_labels = (
        await locked_deadlock_team_labels_for_tournament(
            db_session,
            tournament_id=tournament.id,
            source_assignment_run_id=locked_run.id,
        )
        if locked_run is not None
        else []
    )
    try:
        home_team_id, away_team_id = ensure_match_team_ids_are_locked(
            home_team_id=deadlock_team_id_from_match_label(home_label),
            away_team_id=deadlock_team_id_from_match_label(away_label),
            locked_team_ids={
                team_id
                for label in locked_team_labels
                if (team_id := deadlock_team_id_from_match_label(label)) is not None
            }
            if locked_run is not None
            else set(),
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    match = TournamentMatch(
        tournament_id=tournament.id,
        title=(payload.title or "").strip() or None,
        round_number=payload.round_number,
        sequence_number=payload.sequence_number,
        home_label=home_label,
        away_label=away_label,
        home_team_id=home_team_id,
        away_team_id=away_team_id,
        scheduled_at=payload.scheduled_at or round_time,
        round_scheduled_at=round_time,
        schedule_override=payload.scheduled_at is not None and payload.scheduled_at != round_time,
        status="scheduled",
    )
    db_session.add(match)
    try:
        await db_session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A match already exists for this round and slot.",
        ) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.create",
        subject_type="tournament_match",
        subject_id=match.id,
        payload={
            "tournament_slug": tournament.slug,
            "round_number": match.round_number,
            "sequence_number": match.sequence_number,
        },
    )
    advance_revision(tournament)
    await _commit_bracket_change(db_session, tournament)
    return serialize_match(
        match,
        tournament_status=tournament.status,
        latest_round_number=match.round_number,
    )


@router.patch("/{slug}/matches/{match_id}/status", response_model=TournamentMatchResponse)
async def update_tournament_match_status(
    slug: str,
    match_id: str,
    payload: TournamentMatchStatusUpdateRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentMatchResponse:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    try:
        ensure_expected_revision(tournament, payload.expected_revision)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    match, latest_round, _ = await match_and_rounds_or_404(
        db_session, tournament_id=tournament.id, match_id=match_id,
    )

    try:
        ensure_match_admin_actions_allowed(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if payload.status == "live" and tournament.status != "in_progress":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tournament must be in progress before a match can go live.",
        )
    if payload.status == "live" and (not match.home_team_id or not match.away_team_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Both qualified teams must be known before a match can go live.",
        )

    current_status = match.status
    reactivated_commitments = 0
    if current_status == "completed" and payload.status == "scheduled":
        try:
            reactivated_commitments = await reopen_match(
                db_session, match=match, latest_round_number=latest_round, now=auth_session.now,
            )
        except TournamentWorkflowError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    else:
        try:
            match.status = transition_match_status(current_status, payload.status)
        except TournamentWorkflowError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    if match.status == "scheduled":
        match.home_score = None
        match.away_score = None
        match.winner_side = None
        match.winner_team_id = None
        match.report_note = None
        match.reported_at = None
        match.reported_by_user_id = None

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.status.update",
        subject_type="tournament_match",
        subject_id=match.id,
        payload={
            "tournament_slug": tournament.slug,
            "from_status": current_status,
            "to_status": match.status,
            "reactivated_commitments": reactivated_commitments,
        },
    )
    advance_revision(tournament)
    await _commit_bracket_change(db_session, tournament)
    return serialize_match(
        match,
        tournament_status=tournament.status,
        latest_round_number=latest_round,
    )


@router.patch("/{slug}/rounds/{round_number}/schedule", response_model=TournamentBracketResponse)
async def update_tournament_round_schedule(
    slug: str,
    round_number: Annotated[int, Path(ge=1, le=64)],
    payload: TournamentRoundScheduleUpdateRequest,
    request: Request,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    try:
        ensure_expected_revision(tournament, payload.expected_revision)
        ensure_match_admin_actions_allowed(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    encoding = summary_encoding(request)
    try:
        match_count = await schedule_round(
            db_session,
            tournament_id=tournament.id,
            round_number=round_number,
            scheduled_at=payload.scheduled_at,
            keep_overrides=payload.keep_overrides,
            now=auth_session.now,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if not match_count:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Round not found.")
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="round.schedule.update",
        subject_type="tournament",
        subject_id=tournament.id,
        payload={
            "tournament_slug": tournament.slug,
            "round_number": round_number,
            "match_count": match_count,
            "scheduled_at": payload.scheduled_at.isoformat() if payload.scheduled_at else None,
            "keep_overrides": payload.keep_overrides,
        },
    )
    advance_revision(tournament)
    return await _commit_bracket_summary(db_session, tournament, auth_session, encoding)


@router.patch("/{slug}/matches/{match_id}/schedule", response_model=TournamentMatchResponse | TournamentBracketResponse)
async def update_tournament_match_schedule(
    slug: str,
    match_id: str,
    payload: TournamentMatchScheduleUpdateRequest,
    request: Request,
    return_bracket: Literal["summary"] | None = None,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentMatchResponse | Response:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    try:
        ensure_expected_revision(tournament, payload.expected_revision)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    try:
        ensure_match_admin_actions_allowed(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    match, latest_round, _ = await match_and_rounds_or_404(
        db_session, tournament_id=tournament.id, match_id=match_id,
    )
    scheduled_at = match.round_scheduled_at if payload.inherit_round else payload.scheduled_at
    try:
        await validate_schedule_change(
            db_session,
            tournament_id=tournament.id,
            match_ids={match.id},
            source_ids={
                source for source in (match.home_source_match_id, match.away_source_match_id)
                if source is not None
            },
            scheduled_at=scheduled_at,
            now=auth_session.now,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    encoding = summary_encoding(request) if return_bracket == "summary" else None
    previous_scheduled_at = match.scheduled_at
    match.scheduled_at = scheduled_at
    match.schedule_override = scheduled_at != match.round_scheduled_at
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.schedule.update",
        subject_type="tournament_match",
        subject_id=match.id,
        payload={
            "tournament_slug": tournament.slug,
            "from_scheduled_at": previous_scheduled_at.isoformat() if previous_scheduled_at else None,
            "to_scheduled_at": scheduled_at.isoformat() if scheduled_at else None,
            "schedule_override": match.schedule_override,
        },
    )
    advance_revision(tournament)
    if encoding is not None:
        return await _commit_bracket_summary(db_session, tournament, auth_session, encoding)
    await _commit_bracket_change(db_session, tournament)
    return serialize_match(
        match,
        tournament_status=tournament.status,
        latest_round_number=latest_round,
    )


@router.post("/{slug}/matches/{match_id}/report", response_model=TournamentMatchResponse | TournamentBracketResponse)
async def report_tournament_match(
    slug: str,
    match_id: str,
    payload: TournamentMatchReportRequest,
    request: Request,
    return_bracket: Literal["summary"] | None = None,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentMatchResponse | Response:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    try:
        ensure_expected_revision(tournament, payload.expected_revision)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    match, latest_round, final_round = await match_and_rounds_or_404(
        db_session, tournament_id=tournament.id, match_id=match_id,
    )

    try:
        ensure_match_report_allowed(tournament.status)
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not match.home_team_id or not match.away_team_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Both qualified teams must be known before reporting a result.",
        )

    is_final_match = match.round_number == latest_round == final_round
    match_format = match_format_for_round(
        round_number=match.round_number,
        final_round=final_round,
        match_format=tournament.match_format,
        semifinal_format=tournament.semifinal_format,
        final_format=tournament.final_format,
    )
    try:
        report = resolve_match_report(
            current_status=match.status,
            home_score=payload.home_score,
            away_score=payload.away_score,
            note=(payload.note or "").strip() or None,
            match_format=match_format,
            series_score=payload.series_score,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    encoding = summary_encoding(request) if return_bracket == "summary" else None
    previous_winner = match.winner_team_id
    try:
        progression = await apply_match_report(
            db_session,
            tournament=tournament,
            match=match,
            report=report,
            latest_round_number=latest_round,
            is_final_match=is_final_match,
            now=auth_session.now,
            actor_user_id=auth_session.user.id,
        )
    except (TournamentWorkflowError, TournamentStatusTransitionError, TournamentCompletionError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.report",
        subject_type="tournament_match",
        subject_id=match.id,
        payload={
            "tournament_slug": tournament.slug,
            "home_score": match.home_score,
            "away_score": match.away_score,
            "winner_side": match.winner_side,
            "winner_team_id": match.winner_team_id,
            "status": match.status,
            "previous_winner_team_id": previous_winner,
            "eliminated_team_id": progression.eliminated_team_id,
            "match_format": match_format,
            "reactivated_commitments": progression.reactivated_commitments,
            "released_commitments": progression.released_commitments,
            "tournament_auto_completed": progression.tournament_completed,
        },
    )
    advance_revision(tournament)
    if encoding is not None:
        return await _commit_bracket_summary(db_session, tournament, auth_session, encoding)
    await _commit_bracket_change(db_session, tournament)
    return serialize_match(
        match,
        tournament_status=tournament.status,
        latest_round_number=latest_round,
    )


@router.delete("/{slug}/matches/{match_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tournament_match(
    slug: str,
    match_id: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    tournament = await _lock_managed_bracket(db_session, slug, auth_session)
    match, latest_round, _ = await match_and_rounds_or_404(
        db_session, tournament_id=tournament.id, match_id=match_id,
    )
    if match.home_source_match_id or match.away_source_match_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Generated bracket matches cannot be deleted. Use result recovery instead.",
        )
    dependent_match_id = await db_session.scalar(
        select(TournamentMatch.id).where(
            TournamentMatch.tournament_id == tournament.id,
            or_(
                TournamentMatch.home_source_match_id == match.id,
                TournamentMatch.away_source_match_id == match.id,
            ),
        )
    )
    if dependent_match_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Generated bracket matches cannot be deleted. Use result recovery instead.",
        )

    try:
        ensure_match_deletion_allowed(
            tournament_status=tournament.status,
            current_status=match.status,
            current_round_number=match.round_number,
            latest_round_number=latest_round,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="match.delete",
        subject_type="tournament_match",
        subject_id=match.id,
        payload={
            "tournament_slug": tournament.slug,
            "round_number": match.round_number,
            "sequence_number": match.sequence_number,
            "status": match.status,
        },
    )
    await db_session.delete(match)
    advance_revision(tournament)
    await _commit_bracket_change(db_session, tournament)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{slug}/deadlock/ready-check",
    response_model=TournamentDeadlockReadyCheckStateResponse,
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def get_deadlock_ready_check_state(
    slug: str,
    auth_session=Depends(get_authenticated_session_for_tournament_read),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockReadyCheckStateResponse:
    current_user_id = auth_session.user.id
    preflight = await deadlock_ready_check_read_preflight(
        db_session,
        slug=slug,
        user_id=current_user_id,
    )
    tournament = preflight.tournament
    ensure_deadlock_tournament_format(tournament)
    is_organizer = tournament.organizer_user_id == current_user_id
    if not preflight.has_participant and not is_organizer:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Join the tournament before viewing ready-check state.",
        )
    return await build_deadlock_ready_check_state_response(
        db_session,
        tournament_id=tournament.id,
        current_user_id=current_user_id,
        tournament_bracket_revision=tournament.bracket_revision,
        active_round=preflight.active_round,
        latest_round=preflight.latest_round,
        rounds_loaded=True,
    )


@router.post(
    "/{slug}/deadlock/ready-check/start",
    response_model=TournamentDeadlockReadyRoundResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_deadlock_ready_check(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockReadyRoundResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    ensure_deadlock_tournament_format(tournament)
    if tournament.admin_test_fixture:
        ensure_tournament_manager(auth_session, tournament)
    else:
        ensure_tournament_organizer(auth_session, tournament)
    if tournament.automation_ready_check_closed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock ready-check is already closed.",
        )
    if tournament.ready_check_starts_at is None and tournament.ready_check_ends_at is None:
        # The explicit organizer action is the legacy/manual way to start a
        # round. Give it the same server-known window as a scheduled check so
        # the page timer and vote authorization still share one clock.
        tournament.ready_check_starts_at = auth_session.now
        tournament.ready_check_ends_at = auth_session.now + MANUAL_READY_CHECK_DURATION
    elif tournament.ready_check_starts_at is None or tournament.ready_check_ends_at is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ready Check requires both starts_at and ends_at.",
        )
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock ready-check",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    participant_user_ids = [
        str(user_id)
        for user_id in (
            await db_session.scalars(
                select(TournamentParticipant.user_id).where(
                    TournamentParticipant.tournament_id == tournament.id,
                    TournamentParticipant.status.not_in(INACTIVE_PARTICIPANT_STATUSES),
                )
            )
        ).all()
    ]
    active_round = await deadlock_ready_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    decision = prepare_ready_check_start(participant_user_ids, has_active_round=active_round is not None)
    if decision.status == "already_active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock ready-check is already active.",
        )
    if decision.status == "empty":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No participants are available for ready-check.",
        )

    round_row = TournamentDeadlockReadyRound(
        tournament_id=tournament.id,
        status="active",
        eligible_user_ids=list(decision.user_ids),
        initiated_by_user_id=auth_session.user.id,
    )
    mark_ready_check_started(tournament, now=auth_session.now)
    _invalidate_ready_check_state_cache(tournament.id)
    db_session.add(round_row)
    await db_session.flush()
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.ready_check.start",
        subject_type="tournament_deadlock_ready_round",
        subject_id=str(round_row.id),
        payload={
            "tournament_slug": tournament.slug,
            "eligible_participant_count": len(decision.user_ids),
        },
    )
    await db_session.commit()
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    await db_session.refresh(round_row)
    return await serialize_deadlock_ready_round(
        db_session,
        round_row,
        current_user_id=auth_session.user.id,
    )


@ready_vote_router.post("/{slug}/deadlock/ready-check/vote", response_model=TournamentDeadlockReadyVoteResponse)
async def vote_deadlock_ready_check(
    slug: str,
    payload: TournamentDeadlockReadyVoteRequest,
    request: Request,
) -> TournamentDeadlockReadyVoteResponse:
    admission_controller = get_ready_vote_admission_controller()
    admission_lease = await admission_controller.acquire()
    if admission_lease is None:
        snapshot = admission_controller.snapshot()
        # Keep the retry contract explicit and bounded. Retry-After is an
        # integer-second HTTP hint; the JSON millisecond value gives the
        # browser enough precision to apply jitter without a synchronized
        # retry wave. No database dependency is entered on this branch.
        retry_after_ms = 350 if snapshot.state == READY_VOTE_ADMISSION_SEVERE else 250
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={
                "Cache-Control": "no-store",
                "Retry-After": "1",
            },
            content={
                "code": "READY_VOTE_OVERLOADED",
                "retryable": True,
                "retry_after_ms": retry_after_ms,
            },
        )

    auth_snapshot: ReadyVoteAuthSnapshot | None = None
    current_user_id = "-"
    vote_now: datetime | None = None
    tournament: Any | None = None
    try:
        async with ready_vote_db_session() as db_session:
            auth_snapshot = await authenticate_ready_vote(request, db_session)
            current_user_id = auth_snapshot.user_id
            vote_now = auth_snapshot.now
            preflight_started = time.perf_counter()
            try:
                preflight = await prepare_deadlock_ready_vote(
                    db_session,
                    slug=slug,
                    user_id=current_user_id,
                    choice=payload.choice,
                    now=vote_now,
                )
                # The vote path remains non-locking on Tournament when an
                # active round already exists. It takes User only after any
                # lazy-round Tournament lock, preserving Tournament -> User
                # order while serializing with a global participation ban.
                await lock_user_for_participation(
                    db_session,
                    user_id=current_user_id,
                )
            except TournamentParticipationBanned as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="This account is not eligible to participate in tournaments.",
                ) from exc
            finally:
                record_ready_vote_span("ready_vote_preflight_ms", time.perf_counter() - preflight_started)
            tournament = preflight.tournament
            ensure_deadlock_tournament_format(tournament)
            ensure_deadlock_roster_staging_allowed(
                format_slug=tournament.format_slug,
                tournament_status=tournament.status,
                has_locked_deadlock_roster=preflight.has_locked_roster,
                action_name="Deadlock ready-check voting",
            )
            if not preflight.has_participant:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only joined participants can vote in deadlock ready-check.",
                )
            active_round = preflight.active_round
            if active_round is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Deadlock ready-check is not active.",
                )

            if payload.choice == "yes" and not preflight.has_deadlock_profile:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Complete your Deadlock profile before confirming ready status.",
                )

            if not active_round.user_is_eligible:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not eligible for the active ready-check.",
                )

            upsert_started = time.perf_counter()
            try:
                vote_changed = await upsert_deadlock_ready_vote(
                    db_session,
                    round_id=active_round.id,
                    user_id=current_user_id,
                    choice=payload.choice,
                    responded_at=vote_now,
                )
            finally:
                upsert_elapsed = time.perf_counter() - upsert_started
            record_ready_vote_span("ready_vote_upsert_ms", upsert_elapsed)
            # Counter shards are maintained by the same conditional trigger;
            # their database work is included in this upsert statement.

            commit_started = time.perf_counter()
            try:
                await db_session.commit()
            except IntegrityError as exc:
                await db_session.rollback()
                lifecycle_error = str(exc)
                if not any(
                    marker in lifecycle_error
                    for marker in (
                        "ready vote requires an active ready round",
                        "active ready vote requires active tournament participation",
                    )
                ):
                    raise
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Deadlock ready-check is no longer active."
                        if "ready vote requires an active ready round" in lifecycle_error
                        else "You are no longer an active tournament participant."
                    ),
                ) from exc
            finally:
                record_ready_vote_span("ready_vote_commit_ms", time.perf_counter() - commit_started)

        if vote_changed:
            # Invalidate only after durable commit. Identical duplicates are
            # true no-ops and keep the existing state cache intact.
            _invalidate_ready_check_state_cache(tournament.id)

        # The conditional upsert is the authoritative idempotency check: an
        # unchanged existing choice returns no row, while an insert or changed
        # choice returns the affected vote id.  Avoid a second pre-read on the
        # hot vote path and keep the decision atomic under concurrent requests.
        outcome = "idempotent" if not vote_changed else "accepted"
        starts_at = tournament.ready_check_starts_at
        relative_ms = (
            round((vote_now - starts_at).total_seconds() * 1000)
            if starts_at is not None and vote_now is not None
            else None
        )
        # Successful votes are represented by the authoritative response and
        # request metrics. Keep the per-vote diagnostic available for focused
        # debugging without turning a normal burst into thousands of INFO
        # journal records.
        logger.debug(
            "ready_vote outcome=%s tournament=%s user=%s relative_ms=%s",
            outcome,
            tournament.slug,
            current_user_id,
            relative_ms,
        )
        response_started = time.perf_counter()
        response = TournamentDeadlockReadyVoteResponse(
            round_id=active_round.id,
            tournament_id=active_round.tournament_id,
            status=active_round.status,
            eligible_participant_count=active_round.eligible_participant_count,
            current_user_choice=payload.choice,
            changed=vote_changed,
            server_received_at=vote_now,
        )
        record_ready_vote_span("ready_vote_response_ms", time.perf_counter() - response_started)
        return response
    except TournamentWorkflowError as exc:
        relative_ms = getattr(exc, "relative_ms", None)
        if (
            tournament is not None
            and tournament.ready_check_starts_at is not None
            and vote_now is not None
        ):
            relative_ms = round(
                (vote_now - tournament.ready_check_starts_at).total_seconds() * 1000
            )
        logger.info(
            "ready_vote outcome=rejected tournament=%s reason=%s relative_ms=%s",
            slug,
            str(exc)[:160],
            relative_ms,
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except HTTPException as exc:
        relative_ms = None
        if (
            tournament is not None
            and tournament.ready_check_starts_at is not None
            and vote_now is not None
        ):
            relative_ms = round(
                (vote_now - tournament.ready_check_starts_at).total_seconds() * 1000
            )
        logger.info(
            "ready_vote outcome=rejected tournament=%s status=%s reason=%s relative_ms=%s",
            slug,
            exc.status_code,
            str(exc.detail)[:160],
            relative_ms,
        )
        raise
    finally:
        metrics = current_request_metrics()
        pool_wait_ms = (
            metrics.pool_checkout_wait_seconds * 1000
            if metrics is not None
            else 0.0
        )
        # Release admission even when auth, workflow validation, DB checkout,
        # or the commit is cancelled/fails. Shielding prevents task
        # cancellation from leaking a process-local slot.
        await asyncio.shield(
            admission_lease.release(
                service_ms=(time.perf_counter() - admission_lease.started_at) * 1000,
                pool_wait_ms=pool_wait_ms,
            )
        )


@router.post("/{slug}/deadlock/ready-check/close", response_model=TournamentDeadlockReadyRoundResponse)
async def close_deadlock_ready_check(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockReadyRoundResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    ensure_deadlock_tournament_format(tournament)
    if tournament.admin_test_fixture:
        ensure_tournament_manager(auth_session, tournament)
    else:
        ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock ready-check closure",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    active_round = await deadlock_ready_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock ready-check is not active.",
        )

    active_round.status = "closed"
    active_round.closed_at = auth_session.now
    await freeze_ready_profiles(db_session, tournament=tournament, ready_round=active_round)
    mark_ready_check_closed(tournament, now=auth_session.now)
    _invalidate_ready_check_state_cache(tournament.id)
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.ready_check.close",
        subject_type="tournament_deadlock_ready_round",
        subject_id=str(active_round.id),
        payload={"tournament_slug": tournament.slug},
    )
    await db_session.commit()
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    await db_session.refresh(active_round)
    return await serialize_deadlock_ready_round(
        db_session,
        active_round,
        current_user_id=auth_session.user.id,
    )


@router.get(
    "/{slug}/deadlock/captain-preview",
    response_model=TournamentDeadlockCaptainPreviewResponse,
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def get_deadlock_captain_preview(
    slug: str,
    teams_count: int | None = Query(default=None, ge=2, le=8192),
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockCaptainPreviewResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
    from apps.platform_api.app.services.deadlock_automation import advance_deadlock_tournament_automation

    await advance_deadlock_tournament_automation(
        db_session,
        tournament=tournament,
        now=auth_session.now,
        allow_assignment_generation=False,
    )

    source_round = await deadlock_ready_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if source_round is None:
        source_round = await deadlock_ready_round_for_tournament(
            db_session,
            tournament_id=tournament.id,
            active_only=False,
        )
    if source_round is None:
        return TournamentDeadlockCaptainPreviewResponse(
            teams_count=teams_count or DEFAULT_TEAM_COUNT_LIMIT,
            source_ready_round_id=None,
            ready_player_count=0,
            candidates=[],
        )

    prepared_rows = await deadlock_ready_candidate_rows_for_round(
        db_session,
        tournament_id=tournament.id,
        round_id=source_round.id,
    )
    try:
        effective_teams_count = resolve_effective_teams_count(
            requested_teams_count=teams_count,
            ready_player_count=len(prepared_rows),
        )
    except ValueError:
        effective_teams_count = 0
    preview = build_captain_preview(prepared_rows, effective_teams_count)
    return TournamentDeadlockCaptainPreviewResponse(
        teams_count=effective_teams_count,
        source_ready_round_id=source_round.id,
        ready_player_count=len(prepared_rows),
        candidates=[
            {
                "user_id": candidate.user_id,
                "display_name": candidate.display_name,
                "rank": candidate.rank,
                "subrank": candidate.subrank,
                "playtime": candidate.playtime,
                "captain_priority": candidate.captain_priority,
                "captain_priority_bucket": candidate.captain_priority_bucket,
                "strength": round(candidate.strength, 4),
                "projected_team_id": candidate.projected_team_id,
            }
            for candidate in preview
        ],
    )


@router.get(
    "/{slug}/deadlock/captain-round",
    response_model=TournamentDeadlockCaptainRoundStateResponse,
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def get_deadlock_captain_round_state(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockCaptainRoundStateResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_deadlock_tournament_format(tournament)
    current_user_id = auth_session.user.id
    participant = await joined_participant_for_user(
        db_session,
        tournament_id=tournament.id,
        user_id=current_user_id,
    )
    is_organizer = tournament.organizer_user_id == current_user_id
    if participant is None and not is_organizer:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Join the tournament before viewing captain-round state.",
        )
    from apps.platform_api.app.services.deadlock_automation import advance_deadlock_tournament_automation

    await advance_deadlock_tournament_automation(
        db_session,
        tournament=tournament,
        now=auth_session.now,
        allow_assignment_generation=False,
    )

    active_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    latest_round = active_round or await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=False,
    )
    return TournamentDeadlockCaptainRoundStateResponse(
        active_round=(
            await serialize_deadlock_captain_round(
                db_session,
                active_round,
                current_user_id=current_user_id,
                include_entries=is_organizer,
            )
            if active_round is not None
            else None
        ),
        latest_round=(
            await serialize_deadlock_captain_round(
                db_session,
                latest_round,
                current_user_id=current_user_id,
                include_entries=is_organizer,
            )
            if latest_round is not None
            else None
        ),
    )


@router.post(
    "/{slug}/deadlock/captain-round/start",
    response_model=TournamentDeadlockCaptainRoundResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_deadlock_captain_round(
    slug: str,
    payload: TournamentDeadlockCaptainRoundStartRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockCaptainRoundResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock captain selection",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    active_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_round is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock captain round is already active.",
        )

    active_ready_round = await deadlock_ready_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_ready_round is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Close the active ready-check round before starting captain selection.",
        )

    source_ready_round = await deadlock_closed_ready_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    if source_ready_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Close a ready-check round before starting captain selection.",
        )
    existing_captain_round_id = await db_session.scalar(
        select(TournamentDeadlockCaptainRound.id).where(
            TournamentDeadlockCaptainRound.source_ready_round_id == source_ready_round.id,
        )
    )
    if existing_captain_round_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock captain selection already exists for this ready-check round.",
        )

    candidate_rows = await deadlock_ready_candidate_rows_for_round(
        db_session,
        tournament_id=tournament.id,
        round_id=source_ready_round.id,
    )
    try:
        teams_count = resolve_effective_teams_count(
            requested_teams_count=payload.teams_count,
            ready_player_count=len(candidate_rows),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    round_row = TournamentDeadlockCaptainRound(
        tournament_id=tournament.id,
        source_ready_round_id=source_ready_round.id,
        teams_count=teams_count,
        status="finalized",
        initiated_by_user_id=auth_session.user.id,
        closed_at=auth_session.now,
        finalized_at=auth_session.now,
    )
    db_session.add(round_row)
    await db_session.flush()

    prepared_entries = prepare_captain_round_entries(
        prepare_deadlock_captain_candidate_rows(candidate_rows),
        teams_count,
        auto_assign=True,
    )
    for entry in prepared_entries:
        db_session.add(
            TournamentDeadlockCaptainEntry(
                round_id=round_row.id,
                user_id=entry.user_id,
                offer_order=entry.offer_order,
                state=entry.state,
                assigned_team_id=entry.assigned_team_id,
                responded_at=auth_session.now if entry.state == "assigned" else None,
            )
        )

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.captain_round.start",
        subject_type="tournament_deadlock_captain_round",
        subject_id=str(round_row.id),
        payload={
            "tournament_slug": tournament.slug,
            "source_ready_round_id": source_ready_round.id,
            "requested_teams_count": payload.teams_count,
            "teams_count": teams_count,
            "candidate_count": len(candidate_rows),
            "assigned_count": teams_count,
        },
    )
    await db_session.commit()
    await db_session.refresh(round_row)
    return await serialize_deadlock_captain_round(
        db_session,
        round_row,
        current_user_id=auth_session.user.id,
        include_entries=True,
    )


@router.post(
    "/{slug}/deadlock/captain-round/respond",
    response_model=TournamentDeadlockCaptainRoundResponse,
    include_in_schema=False,
)
async def respond_deadlock_captain_round(
    slug: str,
    payload: TournamentDeadlockCaptainRoundRespondRequest,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockCaptainRoundResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    ensure_deadlock_tournament_format(tournament)
    current_user_id = auth_session.user.id
    initially_banned_at = await db_session.scalar(
        select(User.tournament_banned_at).where(User.id == current_user_id)
    )
    if initially_banned_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is not eligible to participate in tournaments.",
        )
    if payload.decision == "decline":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Captain decline is disabled; captains are selected automatically.",
        )
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock captain offers",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    participant = await joined_participant_for_user(
        db_session,
        tournament_id=tournament.id,
        user_id=current_user_id,
    )
    if participant is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only joined participants can respond to captain offers.",
        )
    from apps.platform_api.app.services.deadlock_automation import advance_deadlock_tournament_automation

    await advance_deadlock_tournament_automation(
        db_session,
        tournament=tournament,
        now=auth_session.now,
        allow_assignment_generation=False,
    )

    # Automation may have committed a due lifecycle transition. Reacquire the
    # aggregate lock and re-read before changing a captain entry so this
    # legacy-compatible writer cannot commit against stale workflow state.
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    try:
        await lock_user_for_participation(db_session, user_id=current_user_id)
    except TournamentParticipationBanned as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is not eligible to participate in tournaments.",
        ) from exc
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock captain offers",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    participant = await joined_participant_for_user(
        db_session,
        tournament_id=tournament.id,
        user_id=current_user_id,
    )
    if participant is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only joined participants can respond to captain offers.",
        )

    active_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock captain round is not active.",
        )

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
    next_state, decision = round_state.respond(current_user_id, payload.decision)
    if decision.status == "missing":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Captain offer for the current user was not found.",
        )
    if decision.status == "closed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock captain round is already closed.",
        )
    if decision.status == "filled":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Captain slots are already filled.",
        )
    if decision.status not in {"updated", "accepted", "declined"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Captain offer is currently {decision.status}.",
        )

    if decision.status == "updated":
        entry_rows_by_user_id = {row.user_id: row for row in entry_rows}
        next_entries_by_user_id = {entry.user_id: entry for entry in next_state.entries}
        for user_id, row in entry_rows_by_user_id.items():
            next_entry = next_entries_by_user_id[user_id]
            if row.state == next_entry.state and row.assigned_team_id == next_entry.assigned_team_id:
                continue
            row.state = next_entry.state
            row.assigned_team_id = next_entry.assigned_team_id
            if next_entry.state in {"accepted", "declined", "cancelled"}:
                row.responded_at = auth_session.now

        await write_audit_log(
            db_session,
            actor_user_id=current_user_id,
            action="tournament.deadlock.captain_round.respond",
            subject_type="tournament_deadlock_captain_round",
            subject_id=str(active_round.id),
            payload={
                "tournament_slug": tournament.slug,
                "decision": payload.decision,
                "newly_offered_user_ids": list(decision.newly_offered_user_ids),
                "cancelled_user_ids": list(decision.cancelled_user_ids),
                "accepted_count": decision.accepted_count,
                "offered_count": decision.offered_count,
            },
        )
        await db_session.commit()

    refreshed_round = await db_session.scalar(
        select(TournamentDeadlockCaptainRound).where(TournamentDeadlockCaptainRound.id == active_round.id)
    )
    if refreshed_round is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Captain round not found.",
        )
    return await serialize_deadlock_captain_round(
        db_session,
        refreshed_round,
        current_user_id=current_user_id,
        include_entries=tournament.organizer_user_id == current_user_id,
    )


@router.post(
    "/{slug}/deadlock/captain-round/close",
    response_model=TournamentDeadlockCaptainRoundResponse,
    include_in_schema=False,
)
async def close_deadlock_captain_round(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockCaptainRoundResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock captain selection",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    active_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock captain round is not active.",
        )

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
    ).close()

    next_entries_by_user_id = {entry.user_id: entry for entry in round_state.entries}
    for row in entry_rows:
        next_entry = next_entries_by_user_id[row.user_id]
        if row.state != next_entry.state:
            row.state = next_entry.state
            if next_entry.state == "cancelled":
                row.responded_at = auth_session.now

    active_round.status = "closed"
    active_round.closed_at = auth_session.now
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.captain_round.close",
        subject_type="tournament_deadlock_captain_round",
        subject_id=str(active_round.id),
        payload={"tournament_slug": tournament.slug},
    )
    await db_session.commit()
    await db_session.refresh(active_round)
    return await serialize_deadlock_captain_round(
        db_session,
        active_round,
        current_user_id=auth_session.user.id,
        include_entries=True,
    )


@router.post(
    "/{slug}/deadlock/captain-round/finalize",
    response_model=TournamentDeadlockCaptainRoundResponse,
    include_in_schema=False,
)
async def finalize_deadlock_captain_round(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockCaptainRoundResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    await db_session.refresh(tournament)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock captain finalization",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    active_round = await deadlock_captain_round_for_tournament(
        db_session,
        tournament_id=tournament.id,
        active_only=True,
    )
    if active_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deadlock captain round is not active.",
        )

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
    if not round_state.can_finalize:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Captain round cannot be finalized until every slot is accepted.",
        )

    accepted_user_ids = [entry.user_id for entry in round_state.entries if entry.state == "accepted"]
    frozen = await load_ready_profile_snapshot(
        db_session,
        tournament_id=tournament.id,
        round_id=active_round.source_ready_round_id,
    )
    if frozen is None:
        rows = await db_session.execute(
            select(DeadlockProfile.user_id, DeadlockProfile.rank, DeadlockProfile.subrank, DeadlockProfile.playtime)
            .where(DeadlockProfile.user_id.in_(accepted_user_ids))
        )
        accepted_candidates = [dict(row._mapping) for row in rows]
    else:
        if any(user_id not in frozen for user_id in accepted_user_ids):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A captain is missing from this Ready Check.",
            )
        accepted_candidates = [{"user_id": user_id, **frozen[user_id]} for user_id in accepted_user_ids]
    assignments = assign_captain_team_numbers(accepted_candidates)
    assigned_team_by_user_id = {assignment.user_id: assignment.team_id for assignment in assignments}

    for row in entry_rows:
        if row.user_id in assigned_team_by_user_id:
            row.state = "assigned"
            row.assigned_team_id = assigned_team_by_user_id[row.user_id]
            row.responded_at = row.responded_at or auth_session.now
        elif row.state in {"queued", "offered"}:
            row.state = "cancelled"
            row.responded_at = auth_session.now

    active_round.status = "finalized"
    active_round.finalized_at = auth_session.now
    active_round.closed_at = active_round.closed_at or auth_session.now
    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.captain_round.finalize",
        subject_type="tournament_deadlock_captain_round",
        subject_id=str(active_round.id),
        payload={
            "tournament_slug": tournament.slug,
            "assigned_captains": [
                {"user_id": user_id, "team_id": team_id}
                for user_id, team_id in sorted(assigned_team_by_user_id.items(), key=lambda item: int(item[1]))
            ],
        },
    )
    await db_session.commit()
    await db_session.refresh(active_round)
    return await serialize_deadlock_captain_round(
        db_session,
        active_round,
        current_user_id=auth_session.user.id,
        include_entries=True,
    )


@router.get(
    "/{slug}/deadlock/auto-assignment",
    response_model=TournamentDeadlockAutoAssignmentStateResponse,
    dependencies=[Depends(ensure_private_tournament_read_membership_is_active)],
)
async def get_deadlock_auto_assignment_state(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockAutoAssignmentStateResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_deadlock_tournament_format(tournament)
    current_user_id = auth_session.user.id
    participant = await joined_participant_for_user(
        db_session,
        tournament_id=tournament.id,
        user_id=current_user_id,
    )
    is_organizer = tournament.organizer_user_id == current_user_id
    if participant is None and not is_organizer:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Join the tournament before viewing Deadlock auto-assignment state.",
        )
    return await build_deadlock_auto_assignment_state_response(
        db_session,
        tournament=tournament,
        auth_session=auth_session,
        include_freshness=True,
    )


@router.post(
    "/{slug}/deadlock/auto-assignment/run-async",
    response_model=TournamentDeadlockAutoAssignmentJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def queue_deadlock_auto_assignment(
    slug: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockAutoAssignmentJobResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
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

    from apps.platform_worker.worker import deadlock_auto_assignment_run

    task = deadlock_auto_assignment_run.apply_async(
        args=[tournament.id, auth_session.user.id],
        expires=900,
    )
    return TournamentDeadlockAutoAssignmentJobResponse(task_id=str(task.id))


@router.post(
    "/{slug}/deadlock/auto-assignment/{run_id}/publish",
    response_model=TournamentDeadlockAutoAssignmentRunResponse,
)
async def publish_deadlock_auto_assignment_run(
    slug: str,
    run_id: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockAutoAssignmentRunResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
    try:
        ensure_deadlock_roster_staging_allowed(
            format_slug=tournament.format_slug,
            tournament_status=tournament.status,
            has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                db_session,
                tournament=tournament,
            ),
            action_name="Deadlock roster publishing",
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    run_row = await lock_deadlock_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
        run_id=run_id,
    )
    if run_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deadlock auto-assignment run not found.",
        )

    current_inputs = await deadlock_latest_auto_assignment_inputs_for_tournament(
        db_session,
        tournament_id=tournament.id,
    )
    run_freshness = await deadlock_auto_assignment_run_freshness(
        db_session,
        tournament_id=tournament.id,
        run_row=run_row,
        current_inputs=current_inputs,
    )
    if run_freshness.is_stale:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=deadlock_auto_assignment_stale_detail(run_freshness.stale_reasons),
        )

    try:
        current_published = await supersede_published_deadlock_assignment_run_for_tournament(
            db_session,
            tournament_id=tournament.id,
            replacement_run_id=run_row.id,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    if run_row.status != "locked":
        try:
            run_row.status = transition_auto_assignment_run_status(run_row.status, "published")
        except AutoAssignmentRunWorkflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        run_row.published_at = auth_session.now
        run_row.published_by_user_id = auth_session.user.id

    try:
        await materialize_assignment_run_teams(
            db_session,
            tournament=tournament,
            run_row=run_row,
            now=auth_session.now,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The assignment could not become current team state: {exc}",
        ) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.auto_assignment.publish",
        subject_type="tournament_deadlock_assignment_run",
        subject_id=run_row.id,
        payload={
            "tournament_slug": tournament.slug,
            "replaced_run_id": current_published.id if current_published is not None and current_published.id != run_row.id else None,
        },
    )
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    invalidate_tournament_runtime_caches(tournament.id)
    await _refresh_tournament_read_models_after_commit(
        tournament.id,
        "teams",
        "workspace_detail",
        "bracket_summary",
        "bracket_full",
    )
    return serialize_deadlock_auto_assignment_run(run_row, freshness=run_freshness)


@router.post(
    "/{slug}/deadlock/auto-assignment/{run_id}/lock",
    response_model=TournamentDeadlockAutoAssignmentRunResponse,
    dependencies=[Depends(admit_roster_lock, scope="function")],
)
async def lock_deadlock_auto_assignment_run(
    slug: str,
    run_id: str,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentDeadlockAutoAssignmentRunResponse:
    tournament = await get_tournament_or_404(db_session, slug)
    tournament = await lock_tournament_for_workflow(db_session, tournament.id)
    ensure_deadlock_tournament_format(tournament)
    ensure_tournament_organizer(auth_session, tournament)
    run_row = await lock_deadlock_assignment_run_for_tournament(
        db_session,
        tournament_id=tournament.id,
        run_id=run_id,
    )
    if run_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deadlock auto-assignment run not found.",
        )

    # The locked service checks published runs and owns legacy lock repair.
    # Keep lifecycle errors ahead of the unpublished-run error for other states.
    if run_row.status not in {"published", "locked"}:
        try:
            ensure_deadlock_roster_staging_allowed(
                format_slug=tournament.format_slug,
                tournament_status=tournament.status,
                has_locked_deadlock_roster=await tournament_has_locked_deadlock_roster(
                    db_session,
                    tournament=tournament,
                ),
                action_name="Deadlock roster locking",
            )
        except TournamentWorkflowError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    try:
        rebalanced, unavailable_user_ids = await finalize_locked_deadlock_assignment_with_commitments(
            db_session,
            tournament=tournament,
            run_row=run_row,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
        )
    except (PlayerCommitmentConflict, IntegrityError) as exc:
        if isinstance(exc, IntegrityError) and not is_commitment_conflict(exc):
            raise
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The roster has an overlapping team commitment.",
        ) from exc
    except (AutoAssignmentError, AutoAssignmentRunWorkflowError, TournamentWorkflowError) as exc:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.deadlock.auto_assignment.lock",
        subject_type="tournament_deadlock_assignment_run",
        subject_id=run_row.id,
        payload={
            "tournament_slug": tournament.slug,
            "rebalanced": rebalanced,
            "unavailable_user_ids": list(unavailable_user_ids),
        },
    )
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    invalidate_tournament_runtime_caches(tournament.id)
    await _refresh_tournament_read_models_after_commit(
        tournament.id,
        "teams",
        "workspace_detail",
        "bracket_summary",
        "bracket_full",
    )
    return serialize_deadlock_auto_assignment_run(run_row)


@router.post(
    "/{slug}/join",
    response_model=TournamentParticipantResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(serialize_tournament_write_invariants)],
)
async def join_tournament(
    slug: str,
    payload: TournamentParticipantJoinRequest,
    request: Request,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentParticipantResponse:
    preflight = await participant_join_preflight(
        db_session,
        slug=slug,
        user_id=auth_session.user.id,
    )
    if preflight is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    try:
        locked_user = ensure_user_can_participate(preflight.locked_user)
    except TournamentParticipationBanned as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if preflight.existing_participant_status is not None and participant_status_is_inactive(
        preflight.existing_participant_status
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Inactive participants cannot change tournament membership; "
                "the organizer must explicitly restore the participant first."
            ),
        )
    tournament = preflight.tournament
    key = request_idempotency_key(request)
    idempotency = None
    if key is not None:
        idempotency = await reserve_mutation_idempotency(
            db_session,
            actor_user_id=locked_user.id,
            scope=f"tournament.join:{tournament.id}",
            key=key,
            request_fingerprint=mutation_payload_fingerprint(
                {"tournament_id": tournament.id, "payload": payload.model_dump(mode="json")}
            ),
        )
    if idempotency is not None and idempotency.replay:
        resource_id = idempotency.record.resource_id
        if resource_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The idempotent join request has not completed yet.",
            )
        existing_participant = await db_session.scalar(
            select(TournamentParticipant).where(
                TournamentParticipant.id == resource_id,
                TournamentParticipant.tournament_id == preflight.tournament.id,
                TournamentParticipant.user_id == auth_session.user.id,
            )
        )
        if existing_participant is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The participant created by this Idempotency-Key no longer exists.",
            )
        return serialize_participant(
            existing_participant,
            auth_session.user.display_name,
        )
    # The route dependency holds Tournament across preflight and reservation.
    # Check time-sensitive invite validity and user rank after any lock wait.
    needs_invite = (
        tournament.visibility == "invite_only" and tournament.organizer_user_id != locked_user.id
    )
    player_rank = None
    if needs_invite:
        supplied_invite = normalize_invite_code(payload.invite_code)
        invite = None
        if supplied_invite:
            params = {"invite_tournament_id": tournament.id, "invite_code": supplied_invite}
            statement = _JOIN_INVITE
            if tournament.allowed_ranks:
                params["rank_user_id"] = locked_user.id
                statement = _JOIN_INVITE_WITH_RANK
            invite = (await db_session.execute(statement, params)).one_or_none()
        if (
            invite is None
            or invite.revoked_at is not None
            or (invite.expires_at is not None and invite.expires_at <= datetime.now(UTC))
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A valid invite code is required to join this private tournament.",
            )
        if tournament.allowed_ranks:
            player_rank = invite.player_rank
    elif tournament.visibility not in {"public", "invite_only"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self-service join is unavailable for this tournament visibility.",
        )
    try:
        ensure_deadlock_registration_changes_allowed(
            format_slug=tournament.format_slug,
            has_locked_deadlock_roster=preflight.has_locked_deadlock_roster,
        )
    except TournamentWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not can_self_join_tournament(tournament.status):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tournament registration is not open right now.",
        )

    if preflight.existing_participant_status is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This user is already registered in the tournament.",
        )
    team_name = normalized_team_name(payload.entry_type, payload.team_name)
    if tournament.allowed_ranks and not needs_invite:
        player_rank = await db_session.scalar(_JOIN_RANK, {"rank_user_id": locked_user.id})
    ensure_participant_join_limits_from_values(
        tournament=tournament,
        player_rank=player_rank,
        has_free_participant_slot=preflight.has_free_participant_slot,
    )
    try:
        participant = await _insert_participant_for_locked_user(
            db_session,
            tournament=tournament,
            user=locked_user,
            entry_type=payload.entry_type,
            team_name=team_name,
        )
    except (IntegrityError, TournamentWorkflowError) as exc:
        # A failed admission ends the entire request, including the key
        # reservation. No subsequent operation needs a savepoint.
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                str(exc)
                if isinstance(exc, TournamentWorkflowError)
                else "This user is already registered in the tournament."
            ),
        ) from exc
    bind_mutation_idempotency_resource(idempotency, participant.id)
    tournament.updated_at = auth_session.now
    profile_access_generation = getattr(
        tournament,
        "profile_access_generation",
        None,
    )
    await db_session.commit()
    await _refresh_tournament_profile_access_after_join(
        tournament.slug,
        auth_session.user.id,
        expected_generation=profile_access_generation,
    )
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    return serialize_participant(participant, auth_session.user.display_name)


@router.delete(
    "/{slug}/join",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(serialize_tournament_write_invariants)],
)
async def leave_tournament(
    slug: str,
    response: Response,
    auth_session=Depends(get_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    tournament = await get_tournament_or_404(db_session, slug)
    if not can_self_leave_tournament(tournament.status):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tournament registrations can no longer be changed.",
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

    participant = await db_session.scalar(
        select(TournamentParticipant).where(
            TournamentParticipant.tournament_id == tournament.id,
            TournamentParticipant.user_id == auth_session.user.id,
        )
    )
    if participant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="You are not registered in this tournament.",
        )
    if participant.status in INACTIVE_PARTICIPANT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Inactive participant records cannot be changed by the participant; "
                "the organizer must explicitly restore the participant first."
            ),
        )
    if participant.status in {"confirmed", "checked_in"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Confirmed participants cannot leave the tournament.",
        )
    active_ready_yes_vote_id = await db_session.scalar(
        select(TournamentDeadlockReadyVote.id)
        .join(
            TournamentDeadlockReadyRound,
            TournamentDeadlockReadyVote.round_id == TournamentDeadlockReadyRound.id,
        )
        .where(
            TournamentDeadlockReadyRound.tournament_id == tournament.id,
            TournamentDeadlockReadyRound.status == "active",
            TournamentDeadlockReadyVote.user_id == auth_session.user.id,
            TournamentDeadlockReadyVote.choice == "yes",
        )
    )
    if active_ready_yes_vote_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Confirmed participants cannot leave the tournament.",
        )

    # The Tournament row is held by the write dependency. This transition
    # removes eligibility and must not wait on the user's row while a ready
    # vote is completing; tournament serialization also orders it against a
    # global participation ban.
    await release_participant_slot(
        db_session,
        participant_id=participant.id,
    )
    if is_solo_tournament_format(tournament.format_slug):
        await prune_participant_from_active_ready_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
            participant_status="withdrawn",
        )
        await prune_participant_from_active_captain_round(
            db_session,
            tournament=tournament,
            user_id=participant.user_id,
            actor_user_id=auth_session.user.id,
            now=auth_session.now,
            participant_status="withdrawn",
        )

    await write_audit_log(
        db_session,
        actor_user_id=auth_session.user.id,
        action="tournament.leave",
        subject_type="tournament_participant",
        subject_id=participant.id,
        payload={"tournament_slug": tournament.slug},
    )
    await db_session.execute(
        delete(TournamentParticipant).where(TournamentParticipant.id == participant.id)
    )
    tournament.updated_at = auth_session.now
    await db_session.commit()
    await _refresh_tournament_profile_access_after_commit(tournament.slug)
    await refresh_tournament_list_read_model_after_commit(tournament.id)
    invalidate_tournament_runtime_caches(tournament.id)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get(
    "/{slug}/profiles/{user_id}",
    response_model=TournamentScopedProfileResponse,
)
async def get_tournament_scoped_profile(
    slug: str,
    user_id: str,
    request: Request,
    auth_session=Depends(get_tournament_profile_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Response:
    current_user_id = auth_session.user.id
    pipeline = await read_tournament_profile_pipeline(
        slug=slug,
        current_user_id=current_user_id,
        target_user_id=user_id,
        profile_key=profile_read_model_key(user_id),
    )
    state = decode_profile_access_state(pipeline.access_raw)
    expected_generation = getattr(
        request.state,
        "tournament_profile_access_generation",
        None,
    )
    if (
        type(expected_generation) is not int
        or expected_generation < 0
        or state is None
        or state.profile_access_generation != expected_generation
    ):
        # A Redis projection is only authoritative for the DB generation read
        # by the membership dependency. Missing generation (for example, the
        # platform-admin fast path) also takes the DB-authoritative route.
        state = None
    profile_payload = profile_read_model_payload(pipeline.profile_raw)

    if state is None:
        record_tournament_profile_access_event("tournament_profile_access_miss")
        async with session_factory()() as access_session:
            state = await refresh_tournament_profile_access_state(
                slug,
                db_session=access_session,
            )
            if state is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Tournament not found.",
                )
            requester_is_viewer = current_user_id in state.viewer_user_ids
            target_is_roster_member = user_id in state.roster_user_ids
    else:
        record_tournament_profile_access_event(
            "tournament_profile_access_hit",
            revision=state.profile_access_generation,
        )
        requester_is_viewer = pipeline.requester_is_viewer
        target_is_roster_member = pipeline.target_is_roster_member

    is_organizer = state.organizer_user_id == current_user_id
    is_admin = auth_session_has_admin_role(auth_session)
    if not requester_is_viewer and not is_organizer and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tournament profiles are visible only to joined participants, the organizer, or platform admins.",
        )
    if not state.roster_ready:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tournament profiles are available after teams are formed.",
        )
    if not target_is_roster_member:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Player is not part of the visible tournament roster.",
        )

    if profile_payload is None:
        record_profile_read_model_event("profile_read_model_miss")
        profile_payload = await get_or_build_profile_read_model(
            user_id,
            pipeline_miss=pipeline.redis_available and pipeline.profile_raw is None,
            tournament_id=state.tournament_id,
        )
    else:
        record_profile_read_model_event(
            "profile_read_model_hit",
            payload_bytes=len(profile_payload),
            revision=profile_read_model_cached_revision(pipeline.profile_raw),
        )
    if profile_payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found.")
    if isinstance(profile_payload, TournamentProfileCard):
        profile_payload = profile_payload.payload
    else:
        profile_payload = await resolve_cached_tournament_profile(
            db_session, profile_payload, tournament_id=state.tournament_id, user_id=user_id
        )
        if profile_payload is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found.")
    return Response(content=profile_payload, media_type="application/json")


@router.get(
    "/{slug}/workspace",
    response_model=TournamentWorkspaceResponse,
    dependencies=[Depends(ensure_workspace_private_membership)],
)
async def get_tournament_workspace(
    slug: str,
    request: Request,
    response: Response,
    participants_limit: int = Query(
        default=25,
        ge=0,
        le=PARTICIPANT_LIST_MAX_LIMIT,
    ),
    participants_offset: int = Query(default=0, ge=0),
    workspace_view: Literal["detail", "bracket", "bracket_summary", "bracket_board"] = Query(default="bracket"),
    teams_view: Literal["full", "summary"] = "full",
    include_current_user: bool = Query(default=True),
    invite_code: str | None = Query(
        default=None,
        min_length=10,
        max_length=24,
        pattern=r"^[A-Za-z0-9]+$",
    ),
    auth_session=Depends(get_optional_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentWorkspaceResponse | Response:
    return await _read_tournament_view(
        _render_tournament_workspace,
        slug=slug,
        request=request,
        response=response,
        participants_limit=participants_limit,
        participants_offset=participants_offset,
        workspace_view=workspace_view,
        teams_view=teams_view,
        include_current_user=include_current_user,
        invite_code=invite_code,
        auth_session=auth_session,
        db_session=db_session,
    )


async def _render_tournament_workspace(
    *,
    slug: str,
    request: Request,
    response: Response,
    participants_limit: int,
    participants_offset: int,
    workspace_view: Literal["detail", "bracket", "bracket_summary", "bracket_board"],
    teams_view: Literal["full", "summary"] = "full",
    include_current_user: bool,
    invite_code: str | None,
    auth_session,
    db_session: AsyncSession,
    use_read_model_cache: bool,
) -> TournamentWorkspaceResponse | Response:
    # The schedule and this timestamp travel in one authoritative response.
    # The browser derives elapsed time from this anchor with performance.now()
    # and never needs an extra request just to cross a known boundary.
    compact_detail = workspace_view == "detail" and teams_view == "summary"
    validator_view = "detail_summary" if compact_detail else workspace_view
    public_snapshot_candidate = bool(
        workspace_view == "detail"
        and participants_limit == 0
        and participants_offset == 0
        and not include_current_user
        # A supplied code needs a current validity check. Its echo must
        # never enter the public snapshot, even after visibility changes.
        and invite_code is None
    )
    conditional_read_candidate = bool(
        request.headers.get("if-none-match", "").strip()
        and public_snapshot_candidate
        and auth_session is not None
        and not auth_session_has_admin_role(auth_session)
    )
    workspace_base_preflight_candidate = bool(
        auth_session is not None
        and invite_code is None
    )
    if conditional_read_candidate:
        with measure_workspace_stage("workspace_conditional_preflight"):
            preflight = await workspace_conditional_preflight(
                db_session,
                slug=slug,
                user_id=auth_session.user.id,
            )
        if preflight is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
        preflight_tournament = preflight.tournament
        if not private_tournament_read_membership_is_active(
            visibility=preflight_tournament.visibility,
            organizer_user_id=preflight_tournament.organizer_user_id,
            user_id=auth_session.user.id,
            participant_status=preflight.participant_status,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Inactive tournament participants cannot access private "
                    "tournament workspace data."
                ),
            )
        ensure_tournament_summary_visible(preflight_tournament, auth_session)
        preflight_is_active_participant = bool(
            preflight.participant_status is not None
            and not participant_status_is_inactive(preflight.participant_status)
        )
        preflight_is_organizer = preflight_tournament.organizer_user_id == auth_session.user.id
        if preflight_is_active_participant and not preflight_is_organizer:
            ensure_tournament_workspace_visible(
                preflight_tournament,
                auth_session=auth_session,
                has_participant_record=True,
            )
            ready_state_version = None
            ready_round_id = None
            ready_current_user_choice = None
            if (
                is_solo_tournament_format(preflight_tournament.format_slug)
                and preflight.ready_round_id is not None
            ):
                ready_state_version = (
                    preflight.ready_round_id * 1_000_000
                    + preflight.ready_count * 1_000
                    + preflight.declined_count
                )
                ready_round_id = preflight.ready_round_id
                ready_current_user_choice = preflight.current_user_choice
            with measure_workspace_stage("workspace_etag"):
                etag = _workspace_etag_from_values(
                    tournament_id=preflight_tournament.id,
                    tournament_state_version=tournament_state_version(
                        preflight_tournament,
                        participant_count=preflight.participant_count,
                    ),
                    workspace_view=validator_view,
                    participants_limit=participants_limit,
                    participants_offset=participants_offset,
                    include_current_user=include_current_user,
                    user_id=auth_session.user.id,
                    bracket_revision=int(preflight_tournament.bracket_revision or 0),
                    ready_check_state_version=ready_state_version,
                    ready_round_id=ready_round_id,
                    ready_check_current_user_choice=ready_current_user_choice,
                    active_commitment_id=preflight.active_commitment_id,
                    current_user_team_id=preflight.current_user_team_id,
                    current_user_is_substitute=preflight.current_user_is_substitute,
                )
                not_modified = _not_modified(request, etag=etag)
            if not_modified is not None:
                await release_db_connection(db_session)
                return not_modified

    if public_snapshot_candidate and use_read_model_cache:
        snapshot = _get_public_workspace_snapshot_cache(slug)
        if snapshot is not None:
            with measure_workspace_stage("workspace_tournament_base"):
                current_tournament = await db_session.scalar(
                    select(Tournament).where(Tournament.slug == slug)
                )
            if current_tournament is not None:
                ensure_tournament_summary_visible(current_tournament, auth_session)
                if (
                    str(current_tournament.id) == snapshot.tournament_id
                    and current_tournament.visibility == "public"
                    and current_tournament.status == "registration_open"
                    and current_tournament.updated_at == snapshot.tournament_updated_at
                ):
                    participant_record: WorkspaceParticipantSnapshot | None = None
                    active_commitment: PlayerTournamentCommitmentResponse | None = None
                    if auth_session is not None:
                        with measure_workspace_stage("workspace_access"):
                            participant_record, active_commitment = await workspace_access_for_user(
                                db_session,
                                tournament_id=current_tournament.id,
                                user_id=auth_session.user.id,
                            )
                    current_user_is_organizer = bool(
                        auth_session is not None
                        and current_tournament.organizer_user_id == auth_session.user.id
                    )
                    if (
                        participant_record is None
                        and not current_user_is_organizer
                        and not auth_session_has_admin_role(auth_session)
                    ):
                        server_time = datetime.now(UTC)
                        with measure_workspace_stage("workspace_serialization"):
                            workspace_response = snapshot.response.model_copy(
                                update={
                                    "server_time": server_time,
                                    "current_user_active_commitment": active_commitment,
                                }
                            )
                        with measure_workspace_stage("workspace_etag"):
                            etag = _workspace_response_etag(
                                workspace_response,
                                workspace_view=validator_view,
                                participants_limit=participants_limit,
                                participants_offset=participants_offset,
                                include_current_user=include_current_user,
                                user_id=(
                                    auth_session.user.id
                                    if auth_session is not None
                                    else "anonymous"
                                ),
                            )
                            not_modified = _conditional_response(request, response, etag=etag)
                        if not_modified is not None:
                            await release_db_connection(db_session)
                            return not_modified
                        with measure_workspace_stage("workspace_serialization"):
                            serialized_response = _serialized_model_response(
                                workspace_response,
                                etag=etag,
                            )
                        await release_db_connection(db_session)
                        return serialized_response

    workflow_requested = workspace_view in {"detail", "bracket"}
    workspace_base_snapshot: WorkspaceBasePreflight | None = None
    if workspace_base_preflight_candidate:
        with measure_workspace_stage("workspace_tournament_base"):
            workspace_base_snapshot = await workspace_base_preflight(
                db_session,
                slug=slug,
                user_id=auth_session.user.id,
                include_ready_check=workflow_requested,
            )
        if workspace_base_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
        tournament = workspace_base_snapshot.tournament
        if (
            not auth_session_has_admin_role(auth_session)
            and not private_tournament_read_membership_is_active(
                visibility=tournament.visibility,
                organizer_user_id=tournament.organizer_user_id,
                user_id=auth_session.user.id,
                participant_status=(
                    workspace_base_snapshot.participant_record.status
                    if workspace_base_snapshot.participant_record is not None
                    else None
                ),
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Inactive tournament participants cannot access private "
                    "tournament workspace data."
                ),
            )
        organizer_display_name = workspace_base_snapshot.organizer_display_name
        organizer_avatar_asset_id = workspace_base_snapshot.organizer_avatar_asset_id
        participant_count = workspace_base_snapshot.participant_count
        locked_roster_count = workspace_base_snapshot.locked_roster_count
    else:
        with measure_workspace_stage("workspace_tournament_base"):
            row = (
                await db_session.execute(
                    tournament_with_counts_stmt().where(Tournament.slug == slug)
                )
            ).first()
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
        (
            tournament,
            organizer_display_name,
            organizer_avatar_asset_id,
            participant_count,
            locked_roster_count,
        ) = row
    normalized_invite_code = normalize_strict_invite_code(invite_code)
    invite_code_record = None
    has_valid_invite_code = False
    with measure_workspace_stage("workspace_invite"):
        if normalized_invite_code:
            invite_code_record = await db_session.scalar(
                select(TournamentInvite).where(
                    TournamentInvite.tournament_id == tournament.id,
                    TournamentInvite.code == normalized_invite_code,
                )
            )
            has_valid_invite_code = bool(
                invite_code_record is not None
                and invite_code_record.revoked_at is None
                and (
                    invite_code_record.expires_at is None
                    or invite_code_record.expires_at > datetime.now(UTC)
                )
            )
    ensure_tournament_summary_visible(
        tournament,
        auth_session,
        has_valid_invite_code=has_valid_invite_code,
    )
    with measure_workspace_stage("workspace_media"):
        cover_media, organizer_avatar_media = await tournament_media_descriptors(
            db_session,
            tournament,
            organizer_avatar_asset_id=organizer_avatar_asset_id,
        )

    participant_record: WorkspaceParticipantSnapshot | None = None
    active_commitment: PlayerTournamentCommitmentResponse | None = None
    if auth_session is not None:
        if workspace_base_snapshot is not None:
            participant_record = workspace_base_snapshot.participant_record
            active_commitment = workspace_base_snapshot.active_commitment
        else:
            with measure_workspace_stage("workspace_access"):
                participant_record, active_commitment = await workspace_access_for_user(
                    db_session,
                    tournament_id=tournament.id,
                    user_id=auth_session.user.id,
                )
    current_user = None
    with measure_workspace_stage("workspace_serialization"):
        if include_current_user and auth_session is not None:
            current_user = await serialize_current_user(
                db_session,
                auth_session.user,
                role_slugs=auth_session.role_slugs,
                private_tournament_monthly_remaining=await private_tournament_monthly_remaining(
                    db_session,
                    organizer_user_id=auth_session.user.id,
                    now=auth_session.now,
                ),
                private_tournament_monthly_limit=PRIVATE_TOURNAMENT_MONTHLY_LIMIT,
            )

    with measure_workspace_stage("workspace_access"):
        has_participant_record = _viewer_has_membership(tournament, auth_session, participant_record)
        workspace_visible = can_view_tournament_workspace_data(
            tournament,
            auth_session=auth_session,
            has_participant_record=has_participant_record,
            has_valid_invite_code=has_valid_invite_code,
        )
    invite_code = validated_workspace_invite_code(
        invite_code_record=invite_code_record,
        has_valid_invite_code=has_valid_invite_code,
        workspace_visible=workspace_visible,
        participant_record=participant_record,
    )
    with measure_workspace_stage("workspace_serialization"):
        tournament_response = serialize_tournament(
            tournament,
            organizer_display_name,
            int(participant_count),
            cover_media=cover_media,
            organizer_avatar_media=organizer_avatar_media,
            has_locked_deadlock_roster=bool(int(locked_roster_count)),
            current_user_participant_status=(
                participant_record.status if participant_record is not None else None
            ),
            invite_code=invite_code,
        )
        if workspace_visible and participant_record is not None and participant_record.status in ACTIVE_PARTICIPANT_STATUSES:
            tournament_response.current_user_team_id = participant_record.team_id
            tournament_response.current_user_is_substitute = participant_record.is_substitute
    if not workspace_visible:
        if tournament.visibility == "invite_only":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A valid invite code or tournament membership is required.",
            )
        server_time = datetime.now(UTC)
        with measure_workspace_stage("workspace_serialization"):
            workspace_response = TournamentWorkspaceResponse(
                tournament=tournament_response,
                server_time=server_time,
                current_user=current_user,
                current_user_active_commitment=active_commitment,
                participants=[],
                participants_total=0,
                participants_limit=participants_limit,
                participants_offset=participants_offset,
                participants_has_more=False,
                participants_available=False,
                bracket=None,
                ready_check=None,
                auto_assignment=None,
                state_version=tournament_response.state_version,
            )
        with measure_workspace_stage("workspace_etag"):
            etag = _workspace_response_etag(
                workspace_response,
                workspace_view=validator_view,
                participants_limit=participants_limit,
                participants_offset=participants_offset,
                include_current_user=include_current_user,
                user_id=auth_session.user.id if auth_session is not None else "anonymous",
            )
            not_modified = _conditional_response(request, response, etag=etag)
        if not_modified is not None:
            await release_db_connection(db_session)
            return not_modified
        with measure_workspace_stage("workspace_serialization"):
            serialized_response = _serialized_model_response(workspace_response, etag=etag)
        await release_db_connection(db_session)
        return serialized_response

    preview = []
    if workspace_view in {"detail", "bracket_board"} and participant_count:
        with measure_workspace_stage("workspace_tournament_base"):
            preview = await registration_preview(
                db_session,
                tournament.id,
                expected_generation=tournament.profile_access_generation,
                participant_user_id=(
                    auth_session.user.id if auth_session is not None and participant_record is not None else None
                ),
            )
    if participants_limit > 0:
        with measure_workspace_stage("workspace_tournament_base"):
            participants, participants_total, participants_has_more = await tournament_participant_page(
                db_session,
                tournament_id=tournament.id,
                limit=participants_limit,
                offset=participants_offset,
                use_read_model_cache=use_read_model_cache,
            )
    else:
        participants = []
        participants_total = int(participant_count)
        participants_has_more = participants_total > participants_offset
    current_user_is_organizer = bool(
        auth_session is not None and tournament.organizer_user_id == auth_session.user.id
    )
    current_user_can_manage_bracket = bool(
        auth_session is not None
        and (
            current_user_is_organizer
            or auth_session_has_admin_role(auth_session)
        )
    )
    assignment_latest_run: TournamentDeadlockAssignmentRun | None = None
    assignment_published_run: TournamentDeadlockAssignmentRun | None = None
    is_solo_format = is_solo_tournament_format(tournament.format_slug)
    assignment_runs_loaded = not is_solo_format
    with measure_workspace_stage("workspace_bracket"):
        if workspace_view == "bracket_summary":
            bracket = build_tournament_workspace_bracket_summary_response(
                tournament=tournament,
                can_manage=current_user_can_manage_bracket,
            )
        elif workspace_view == "detail":
            bracket = await build_tournament_workspace_detail_bracket_response(
                db_session,
                tournament=tournament,
                can_manage=current_user_can_manage_bracket,
                summary=compact_detail,
                use_read_model_cache=use_read_model_cache,
            )
        else:
            bracket = await build_tournament_bracket_response(
                db_session,
                tournament=tournament,
                auth_session=auth_session,
                has_participant_record=has_participant_record,
                has_valid_invite_code=has_valid_invite_code,
                include_team_members=workspace_view == "bracket",
                use_read_model_cache=use_read_model_cache,
            )
    ready_check: TournamentDeadlockReadyCheckStateResponse | None = None
    auto_assignment: TournamentDeadlockAutoAssignmentStateResponse | None = None
    current_user_can_view_deadlock_state = bool(
        auth_session is not None
        and (
            tournament.organizer_user_id == auth_session.user.id
            or (
                participant_record is not None
                and not participant_status_is_inactive(participant_record.status)
            )
        )
    )
    include_workflow = is_solo_format and workflow_requested
    with measure_workspace_stage("workspace_ready_check"):
        if include_workflow and current_user_is_organizer:
            assignment_latest_run, assignment_published_run = await deadlock_auto_assignment_state_runs_for_tournament(
                db_session,
                tournament_id=tournament.id,
            )
            assignment_runs_loaded = True
        if include_workflow and current_user_can_view_deadlock_state:
            if workspace_base_snapshot is not None:
                ready_check = _ready_check_state_response_from_preflight(
                    workspace_base_snapshot.ready_check,
                )
            else:
                ready_check = await build_deadlock_ready_check_state_response(
                    db_session,
                    tournament_id=tournament.id,
                    current_user_id=auth_session.user.id,
                    tournament_bracket_revision=(
                        tournament.bracket_revision if use_read_model_cache else None
                    ),
                )
        if include_workflow and current_user_is_organizer:
            auto_assignment = await build_deadlock_auto_assignment_state_response(
                db_session,
                tournament=tournament,
                auth_session=auth_session,
                include_freshness=False,
                latest_run=assignment_latest_run,
                published_run=assignment_published_run,
                assignment_runs_loaded=assignment_runs_loaded,
            )

    server_time = datetime.now(UTC)
    with measure_workspace_stage("workspace_serialization"):
        workspace_response = TournamentWorkspaceResponse(
            tournament=tournament_response,
            server_time=server_time,
            current_user=current_user,
            current_user_active_commitment=active_commitment,
            participants=participants,
            registration_preview=preview,
            participants_total=participants_total,
            participants_limit=participants_limit,
            participants_offset=participants_offset,
            participants_has_more=participants_has_more,
            participants_available=True,
            bracket=bracket,
            ready_check=ready_check,
            auto_assignment=auto_assignment,
            state_version=tournament_response.state_version,
        )
    if (
        use_read_model_cache
        and public_snapshot_candidate
        and tournament.visibility == "public"
        and tournament.status == "registration_open"
        and participant_record is None
        and not current_user_is_organizer
        and not auth_session_has_admin_role(auth_session)
    ):
        _set_public_workspace_snapshot_cache(
            tournament.slug,
            tournament_id=str(tournament.id),
            tournament_updated_at=tournament.updated_at,
            response=workspace_response.model_copy(
                update={
                    "tournament": tournament_response.model_copy(
                        update={}
                    ),
                    "current_user": None,
                    "current_user_active_commitment": None,
                }
            ),
        )
    with measure_workspace_stage("workspace_etag"):
        etag = _workspace_response_etag(
            workspace_response,
            workspace_view=validator_view,
            participants_limit=participants_limit,
            participants_offset=participants_offset,
            include_current_user=include_current_user,
            user_id=auth_session.user.id if auth_session is not None else "anonymous",
        )
        if workspace_view == "bracket_board":
            # Roles and the presented invite can change without a bracket revision.
            etag = _representation_etag(
                etag,
                bracket.can_manage,
                invite_code_record.id if invite_code and invite_code_record is not None else None,
            )
        not_modified = _conditional_response(request, response, etag=etag)
    if not_modified is not None:
        await release_db_connection(db_session)
        return not_modified
    with measure_workspace_stage("workspace_serialization"):
        serialized_response = _serialized_model_response(workspace_response, etag=etag)
    await release_db_connection(db_session)
    return serialized_response


@router.get(
    "/{slug}",
    response_model=TournamentResponse,
    dependencies=[Depends(enforce_tournament_bearer_read_rate_limit)],
)
async def get_tournament(
    slug: str,
    invite_code: str | None = Query(
        default=None,
        min_length=10,
        max_length=24,
        pattern=r"^[A-Za-z0-9]+$",
    ),
    auth_session=Depends(get_optional_authenticated_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> TournamentResponse:
    row = (
        await db_session.execute(
            tournament_with_counts_stmt().where(Tournament.slug == slug)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    (
        tournament,
        organizer_display_name,
        organizer_avatar_asset_id,
        participant_count,
        locked_roster_count,
    ) = row
    ensure_tournament_summary_visible(
        tournament,
        auth_session,
        has_valid_invite_code=await valid_invite_code_for_tournament(
            db_session, tournament=tournament, invite_code=invite_code
        ),
    )
    cover_media, organizer_avatar_media = await tournament_media_descriptors(
        db_session,
        tournament,
        organizer_avatar_asset_id=organizer_avatar_asset_id,
    )
    return serialize_tournament(
        tournament,
        organizer_display_name,
        int(participant_count),
        cover_media=cover_media,
        organizer_avatar_media=organizer_avatar_media,
        has_locked_deadlock_roster=bool(int(locked_roster_count)),
    )
