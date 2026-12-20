from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class AdminTournamentParticipationBanSummary(BaseModel):
    active: bool
    reason: str | None
    created_at: datetime | None
    actor_user_id: str | None


class AdminTournamentParticipantCapabilities(BaseModel):
    can_remove: bool
    can_change_status: bool
    blocked_reason: str | None = None
    blocked_reason_code: str | None = None


class AdminTournamentParticipantsCapabilities(BaseModel):
    can_add: bool
    blocked_reason: str | None = None
    blocked_reason_code: str | None = None


class AdminTournamentParticipantResponse(BaseModel):
    id: str
    tournament_id: str
    user_id: str
    display_name: str
    handle: str | None = None
    status: str
    entry_type: str
    team_name: str | None
    moderation_note: str | None
    moderated_at: datetime | None
    moderated_by_user_id: str | None
    created_at: datetime
    available_statuses: list[str]
    capabilities: AdminTournamentParticipantCapabilities
    tournament_participation_ban: AdminTournamentParticipationBanSummary | None


class AdminTournamentParticipantsListResponse(BaseModel):
    items: list[AdminTournamentParticipantResponse]
    total: int
    limit: int
    offset: int
    has_more: bool
    capabilities: AdminTournamentParticipantsCapabilities


class AdminTournamentParticipantAddRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=36)
    entry_type: str = Field(default="solo", pattern="^solo$")
    team_name: None = None
    note: str | None = Field(default=None, max_length=1000)


class AdminTournamentParticipantModerationRequest(BaseModel):
    status: str = Field(
        pattern="^(registered|confirmed|checked_in|withdrawn|disqualified)$"
    )
    moderation_note: str | None = Field(default=None, max_length=1000)


class AdminTournamentParticipantRemoveRequest(BaseModel):
    note: str = Field(min_length=3, max_length=1000)


class AdminTournamentBanParticipationReference(BaseModel):
    participant_id: str
    tournament_id: str
    slug: str
    name: str
    tournament_status: str
    participant_status: str
    effect: str
    reason: str | None
    resolution: str | None


class AdminTournamentBanCapabilities(BaseModel):
    can_ban: bool
    can_unban: bool
    blocked_reason: str | None = None
    blocked_reason_code: str | None = None


class AdminTournamentBanMutationRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)
    preview_token: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    confirmed: bool


class AdminTournamentBanResponse(BaseModel):
    user_id: str
    active: bool
    reason: str | None
    created_at: datetime | None
    changed_at: datetime | None
    actor_user_id: str | None
    preview_token: str
    requires_confirmation: bool
    active_participation_count: int
    planned_participations: list[AdminTournamentBanParticipationReference]
    remaining_participations: list[AdminTournamentBanParticipationReference]
    changed_participations: int
    capabilities: AdminTournamentBanCapabilities
