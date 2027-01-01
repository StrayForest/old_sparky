from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import re
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from python_packages.platform_domain.deadlock.constants import RANKS
from python_packages.platform_domain.tournament_dates import tournament_dates
from python_packages.platform_domain.tournaments import READY_CHECK_MAX_DURATION_SECONDS


class HealthResponse(BaseModel):
    status: str
    service: str


class HomePatchResponse(BaseModel):
    id: str
    title: str
    excerpt: str
    published_at: datetime
    url: str


class HomeVideoResponse(BaseModel):
    id: str
    title: str
    published_at: datetime
    url: str
    thumbnail_url: str


class HomeContentResponse(BaseModel):
    patches: list[HomePatchResponse] = Field(default_factory=list)
    videos: list[HomeVideoResponse] = Field(default_factory=list)
    generated_at: datetime
    patches_available: bool = False
    videos_available: bool = False


class PatchSitemapEntryResponse(BaseModel):
    id: str = Field(pattern=r"^\d+$", min_length=1, max_length=32)
    published_at: datetime


class PatchSitemapIndexResponse(BaseModel):
    patches: list[PatchSitemapEntryResponse] = Field(
        default_factory=list,
        max_length=4,
    )


class DeadlockGameAssetResponse(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    draft_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    image_url: str = Field(min_length=1, max_length=1000)
    image_candidates: list[str] = Field(default_factory=list, max_length=4)
    source_available: bool = True

    @model_validator(mode="after")
    def validate_image_candidates(self) -> "DeadlockGameAssetResponse":
        if self.image_candidates and self.image_url != self.image_candidates[0]:
            raise ValueError("Hero image_url must match the first image candidate.")
        if len(set(self.image_candidates)) != len(self.image_candidates):
            raise ValueError("Hero image candidates must be unique.")
        return self


class DeadlockGameAssetsResponse(BaseModel):
    heroes: list[DeadlockGameAssetResponse] = Field(default_factory=list, max_length=200)
    ranks: list[DeadlockGameAssetResponse] = Field(default_factory=list, max_length=32)


class PatchAbilityStatResponse(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=80)
    identity: str | None = Field(default=None, max_length=120)
    type: str | None = Field(default=None, max_length=32)
    unit: str | None = Field(default=None, max_length=32)
    tier: int | None = Field(default=None, ge=1, le=32)
    scaling: dict[str, str] | None = None
    upgrade_type: str | None = Field(default=None, max_length=32)


class PatchChangeGroupResponse(BaseModel):
    heading_index: int = Field(ge=0, le=499)
    description_start: int = Field(ge=1, le=500)
    description_end: int = Field(ge=2, le=500)


class PatchChangeListResponse(BaseModel):
    start: int = Field(ge=0, le=499)
    end: int = Field(ge=1, le=500)
    ordered: bool = False


class PatchReferenceEntityResponse(BaseModel):
    kind: Literal["hero", "ability", "item"]
    name: str = Field(min_length=1, max_length=120)
    display_name: str | None = Field(default=None, max_length=120)
    icon_url: str | None = Field(default=None, max_length=1000)
    description: str | None = Field(default=None, max_length=2400)


class PatchChangeReferenceResponse(BaseModel):
    change_index: int = Field(ge=0, le=499)
    entities: list[PatchReferenceEntityResponse] = Field(min_length=1, max_length=4)


class PatchAbilityResponse(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    display_name: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=2400)
    presentation_kind: Literal["balance", "introduction", "replacement"] = "balance"
    stats: list[PatchAbilityStatResponse] = Field(default_factory=list, max_length=32)
    stats_pending: bool = False
    icon_url: str | None = Field(default=None, max_length=1000)
    changes: list[str] = Field(default_factory=list, max_length=100)
    change_groups: list[PatchChangeGroupResponse] = Field(default_factory=list, max_length=50)
    change_headings: list[int] = Field(default_factory=list, max_length=100)
    change_lists: list[PatchChangeListResponse] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_change_groups(self) -> "PatchAbilityResponse":
        _validate_patch_change_groups(self.changes, self.change_groups)
        _validate_patch_change_structure(
            self.changes, self.change_groups, self.change_headings, self.change_lists
        )
        return self


def _validate_patch_change_groups(
    changes: list[str],
    groups: list[PatchChangeGroupResponse],
) -> None:
    previous_end = -1
    for group in groups:
        if not (
            group.heading_index < group.description_start < group.description_end <= len(changes)
            and group.heading_index >= previous_end
        ):
            raise ValueError("Patch change group indexes must be ordered and inside changes.")
        previous_end = group.description_end


def _validate_patch_change_structure(
    changes: list[str],
    groups: list[PatchChangeGroupResponse],
    headings: list[int],
    lists: list[PatchChangeListResponse],
) -> None:
    if (
        headings != sorted(set(headings))
        or any(type(index) is not int or not 0 <= index < len(changes) for index in headings)
    ):
        raise ValueError("Patch change heading indexes must be unique, ordered and inside changes.")
    if any(
        heading == group.heading_index
        or group.description_start <= heading < group.description_end
        for heading in headings
        for group in groups
    ):
        raise ValueError("Patch change headings cannot overlap an existing group.")
    previous_end = -1
    for descriptor in lists:
        if not (descriptor.start < descriptor.end <= len(changes)) or descriptor.start < previous_end:
            raise ValueError("Patch change list indexes must be ordered and inside changes.")
        if any(
            descriptor.start < group.description_end
            and descriptor.end > group.description_start
            for group in groups
        ):
            raise ValueError("Patch change lists cannot overlap grouped list descriptions.")
        if any(descriptor.start <= heading < descriptor.end for heading in headings):
            raise ValueError("Patch change lists cannot contain standalone headings.")
        previous_end = descriptor.end


def _validate_patch_change_references(
    changes: list[str],
    references: list[PatchChangeReferenceResponse],
) -> None:
    previous_index = -1
    for reference in references:
        if reference.change_index >= len(changes) or reference.change_index <= previous_index:
            raise ValueError("Patch change references must be ordered and inside changes.")
        identities = [(entity.kind, entity.name.casefold()) for entity in reference.entities]
        if len(identities) != len(set(identities)):
            raise ValueError("Patch change references cannot duplicate an entity.")
        previous_index = reference.change_index


_ESCAPED_PATCH_SCOPE_MARKER = re.compile(
    r"^\\\[\s*(?:general|items|heroes|objectives)\s*\]$",
    re.IGNORECASE,
)


class PatchSectionResponse(BaseModel):
    kind: Literal["general", "objective", "item", "hero"]
    title: str = Field(min_length=1, max_length=120)
    hero_name: str | None = Field(default=None, max_length=80)
    hero_display_name: str | None = Field(default=None, max_length=120)
    hero_image_url: str | None = Field(default=None, max_length=1000)
    hero_image_candidates: list[str] = Field(default_factory=list, max_length=4)
    hero_presentation_kind: Literal["balance", "introduction"] | None = None
    mode_name: str | None = Field(default=None, max_length=80)
    hero_description: str | None = Field(default=None, max_length=8000)
    hero_metadata_pending: bool = False
    item_name: str | None = Field(default=None, max_length=120)
    item_category: Literal["weapon", "vitality", "spirit"] | None = None
    item_icon_url: str | None = Field(default=None, max_length=1000)
    objective_key: Literal["urn", "unstable_rift", "mid_boss"] | None = None
    objective_icon_url: str | None = Field(default=None, max_length=1000)
    changes: list[str] = Field(default_factory=list, max_length=500)
    change_groups: list[PatchChangeGroupResponse] = Field(default_factory=list, max_length=50)
    change_headings: list[int] = Field(default_factory=list, max_length=100)
    change_lists: list[PatchChangeListResponse] = Field(default_factory=list, max_length=50)
    change_references: list[PatchChangeReferenceResponse] = Field(default_factory=list, max_length=500)
    abilities: list[PatchAbilityResponse] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_kind_metadata(self) -> "PatchSectionResponse":
        _validate_patch_change_groups(self.changes, self.change_groups)
        _validate_patch_change_structure(
            self.changes, self.change_groups, self.change_headings, self.change_lists
        )
        _validate_patch_change_references(self.changes, self.change_references)
        if any(_ESCAPED_PATCH_SCOPE_MARKER.fullmatch(change.strip()) for change in self.changes):
            raise ValueError("Patch scope markers cannot be published as change text.")
        if self.kind == "hero":
            if self.hero_name is None:
                raise ValueError("Hero patch sections require hero_name.")
            if self.hero_image_candidates and self.hero_image_url != self.hero_image_candidates[0]:
                raise ValueError("Hero image URL must match the first candidate.")
            if len(set(self.hero_image_candidates)) != len(self.hero_image_candidates):
                raise ValueError("Hero image candidates must be unique.")
            if any(
                value is not None
                for value in (
                    self.item_name,
                    self.item_category,
                    self.item_icon_url,
                    self.objective_key,
                    self.objective_icon_url,
                )
            ):
                raise ValueError("Hero patch sections cannot include item or objective metadata.")
            return self

        if self.mode_name is not None:
            raise ValueError("Only hero patch sections can include a mode name.")

        if self.kind == "item":
            if self.item_name is None or self.item_category is None:
                raise ValueError("Item patch sections require item_name and item_category.")
            if any(
                value is not None
                for value in (
                    self.hero_name,
                    self.hero_display_name,
                    self.hero_image_url,
                    self.hero_image_candidates or None,
                    self.hero_description,
                    self.objective_key,
                    self.objective_icon_url,
                )
            ) or self.abilities or self.hero_metadata_pending:
                raise ValueError("Item patch sections cannot include hero or objective metadata.")
            return self

        if self.kind == "objective":
            if self.objective_key is None:
                raise ValueError("Objective patch sections require objective_key.")
            if any(
                value is not None
                for value in (
                    self.hero_name,
                    self.hero_display_name,
                    self.hero_image_url,
                    self.hero_image_candidates or None,
                    self.hero_description,
                    self.item_name,
                    self.item_category,
                    self.item_icon_url,
                )
            ) or self.abilities or self.hero_metadata_pending:
                raise ValueError("Objective patch sections cannot include hero or item metadata.")
            return self

        if any(
            value is not None
            for value in (
                self.hero_name,
                self.hero_display_name,
                self.hero_image_url,
                self.hero_image_candidates or None,
                self.hero_description,
                self.item_name,
                self.item_category,
                self.item_icon_url,
                self.objective_key,
                self.objective_icon_url,
            )
        ) or self.abilities or self.hero_metadata_pending:
            raise ValueError("General patch sections cannot include entity metadata.")
        return self


class PatchDetailResponse(BaseModel):
    id: str
    title: str = Field(min_length=1, max_length=180)
    published_at: datetime
    url: str = Field(max_length=1000)
    content: str = Field(max_length=30000)
    sections: list[PatchSectionResponse] = Field(default_factory=list, max_length=100)
    canonical_entity_names: list[str] = Field(default_factory=list, max_length=2000)
    hero_metadata_pending: bool = False


class SupportStatusResponse(BaseModel):
    configured: bool


class SupportMessageRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: EmailStr = Field(max_length=254)
    category: Literal["account", "tournament", "technical", "rules", "other"]
    message: str = Field(min_length=10, max_length=1000)
    website: str = Field(default="", max_length=200)

    @field_validator("name", "message", mode="before")
    @classmethod
    def strip_support_text(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class SupportMessageResponse(BaseModel):
    accepted: bool


class RegisterRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=10, max_length=128)
    display_name: str = Field(min_length=2, max_length=15)
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)


class LoginRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=10, max_length=128)
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)


class PasswordResetRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)


class PasswordResetCodeVerifyRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class PasswordResetConfirmRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")
    new_password: str = Field(min_length=10, max_length=128)


class EmailVerificationConfirmRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class EmailVerificationResendRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)


class SteamAuthStartRequest(BaseModel):
    return_to: str = Field(default="/", min_length=1, max_length=512)


class SteamAuthStartResponse(BaseModel):
    authorization_url: str
    expires_at: datetime


class GoogleAuthStartRequest(BaseModel):
    return_to: str = Field(default="/", min_length=1, max_length=512)


class GoogleAuthStartResponse(BaseModel):
    authorization_url: str
    expires_at: datetime


class EmailLinkRequest(BaseModel):
    email: EmailStr = Field(max_length=254)


class EmailLinkConfirmRequest(EmailLinkRequest):
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class EmailChangeRequest(EmailLinkRequest):
    current_password: str = Field(min_length=1, max_length=128)


class AccountSecurityUpdateRequest(BaseModel):
    current_password: str | None = Field(default=None, min_length=1, max_length=128)
    email: EmailStr | None = Field(default=None, max_length=254)
    new_password: str | None = Field(default=None, min_length=10, max_length=128)

    @model_validator(mode="after")
    def validate_change(self) -> "AccountSecurityUpdateRequest":
        if self.email is None and self.new_password is None:
            raise ValueError("Provide a new email or password.")
        return self


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: EmailStr | None
    display_name: str
    status: str
    created_at: datetime
    roles: list[str]
    can_create_public_tournaments: bool = False
    public_tournament_credits: int = 0
    private_tournament_credits: int = 0
    private_tournament_monthly_remaining: int = Field(default=1, ge=0, le=1)
    private_tournament_monthly_limit: int = Field(default=1, ge=1, le=1)
    avatar_url: str | None = None
    avatar_media: MediaDescriptorResponse | None = None
    steam_id: str | None = None
    steam_linked: bool = False
    has_password: bool = False
    can_unlink_steam: bool = False


class AdminUserCapabilitiesResponse(BaseModel):
    can_change_admin_role: bool = False


class AdminUserResponse(UserResponse):
    """Admin view may include retained QA users with reserved email domains."""

    email: str | None
    tournament_banned: bool = False
    capabilities: AdminUserCapabilitiesResponse = Field(
        default_factory=AdminUserCapabilitiesResponse
    )


class AdminUserTournamentCreditsUpdateRequest(BaseModel):
    public_tournament_credits: int = Field(ge=0, le=1000)
    private_tournament_credits: int = Field(ge=0, le=1000)
    note: str = Field(min_length=3, max_length=500)


class AdminUserRoleUpdateRequest(BaseModel):
    is_admin: bool
    note: str = Field(min_length=3, max_length=500)


class AuthSessionResponse(BaseModel):
    user: UserResponse
    expires_at: datetime


class RegistrationResponse(BaseModel):
    # Verified registration withholds the account object. A duplicate active
    # account receives the same accepted result as a new/pending registration,
    # so account fields cannot become an enumeration oracle.
    user: UserResponse | None = None
    expires_at: datetime | None = None
    verification_required: bool = False
    retry_after_seconds: int | None = Field(default=None, ge=1, le=3600)


class AuthActionAcceptedResponse(BaseModel):
    accepted: bool = True
    retry_after_seconds: int | None = Field(default=None, ge=1, le=3600)


class AuthSessionListItemResponse(BaseModel):
    id: str
    ip_address: str | None = None
    user_agent: str | None = None
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    is_current: bool = False


class CsrfTokenResponse(BaseModel):
    csrf_token: str = Field(min_length=32, max_length=128)


class AuthSecurityConfigResponse(BaseModel):
    public_registration_enabled: bool
    email_verification_required: bool
    turnstile_mode: str
    turnstile_site_key: str | None = None
    steam_login_enabled: bool = False
    google_login_enabled: bool = False


class MediaVariantResponse(BaseModel):
    name: str
    width: int
    height: int
    byte_size: int
    url: str


class MediaDescriptorResponse(BaseModel):
    asset_id: str
    purpose: str
    status: str
    error_code: str | None = None
    variants: list[MediaVariantResponse] = Field(default_factory=list)


class AuthBootstrapResponse(BaseModel):
    """Small authoritative identity snapshot for the global SSR shell.

    Profile, Steam, password and monthly-quota fields intentionally stay on
    ``/users/me``.  The identity and role values come from the current DB
    session; only the avatar representation may come from the versioned
    profile read model.
    """

    id: str
    email: EmailStr | None
    display_name: str
    status: str
    created_at: datetime
    roles: list[str]
    can_create_public_tournaments: bool = False
    public_tournament_credits: int = 0
    private_tournament_credits: int = 0
    avatar_url: str | None = None
    avatar_media: MediaDescriptorResponse | None = None


# UserResponse is declared before media contracts so auth contracts stay
# grouped together. Resolve that one intentional forward reference once the
# descriptor class exists.
UserResponse.model_rebuild()
AdminUserResponse.model_rebuild()
AuthSessionResponse.model_rebuild()
RegistrationResponse.model_rebuild()


class MediaAcceptedResponse(BaseModel):
    asset_id: str
    status: str
    status_url: str


class MediaDeleteAcceptedResponse(BaseModel):
    asset_id: str | None = None
    status: Literal["cleanup_pending", "deleted"]


class ProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: str
    display_name: str
    handle: str | None
    avatar_url: str | None
    banner_url: str | None
    banner_removed: bool
    avatar_media: MediaDescriptorResponse | None = None
    banner_media: MediaDescriptorResponse | None = None
    bio: str | None
    contact_email: str | None
    region: str | None
    steam_id: str | None
    steam_linked: bool = False
    discord_account: str | None
    captain_team_name: str | None = None
    updated_at: datetime


class MyProfileResponse(ProfileResponse):
    account_email: EmailStr | None
    telegram_account: str | None
    show_discord: bool
    show_telegram: bool
    team_avatar_media: MediaDescriptorResponse | None = None


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=2, max_length=15)
    handle: str | None = Field(default=None, min_length=2, max_length=40)
    bio: str | None = Field(default=None, max_length=800)
    contact_email: EmailStr | None = Field(default=None, max_length=254)
    region: str | None = Field(default=None, max_length=40)
    discord_account: str | None = Field(default=None, max_length=64)
    telegram_account: str | None = Field(default=None, max_length=64)
    show_discord: bool = Field(default=True, strict=True)
    show_telegram: bool = Field(default=True, strict=True)
    captain_team_name: str | None = Field(default=None, max_length=15)

    @field_validator("display_name", "discord_account", "telegram_account", mode="before")
    @classmethod
    def trim_player_fields(cls, value):
        return value.strip() if isinstance(value, str) else value


class DeadlockProfileUpdateRequest(BaseModel):
    rank: str = Field(min_length=3, max_length=32)
    subrank: int = Field(ge=1, le=6)
    playtime: str = Field(min_length=3, max_length=20)
    roles: list[str] = Field(min_length=1, max_length=4)
    pool: list[str] = Field(default_factory=list, max_length=12)
    captain_priority: str | None = Field(default=None, max_length=20)


class DeadlockProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: str
    rank: str
    subrank: int
    playtime: str
    roles: list[str]
    pool: list[str]
    captain_priority: str | None
    updated_at: datetime


class PublicProfileResponse(BaseModel):
    user_id: str
    display_name: str
    handle: str
    avatar_url: str | None
    banner_url: str | None
    banner_removed: bool
    avatar_media: MediaDescriptorResponse | None = None
    banner_media: MediaDescriptorResponse | None = None
    bio: str | None
    region: str | None
    discord_account: str | None
    telegram_account: str | None
    team_avatar_media: MediaDescriptorResponse | None = None
    captain_team_name: str | None = None
    deadlock_profile: DeadlockProfileResponse | None = None


class _TournamentDatesRequest(BaseModel):
    starts_at: datetime | None = None
    ends_on: date | None = Field(
        default=None,
        description="Inclusive last day in Europe/Moscow. Defaults to the start day.",
    )

    @field_validator("ends_on", mode="before")
    @classmethod
    def validate_calendar_date(cls, value: object) -> object:
        # A timestamp at midnight and a Unix time also coerce to a Pydantic
        # date. Neither is an unambiguous date-only API input.
        if value is None or type(value) is date:
            return value
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Tournament end must be a YYYY-MM-DD date.")
        return value

    @model_validator(mode="after")
    def validate_tournament_dates(self) -> "_TournamentDatesRequest":
        tournament_dates(self.starts_at, self.ends_on)
        return self

    @property
    def effective_ends_on(self) -> date | None:
        dates = tournament_dates(self.starts_at, self.ends_on)
        return dates[1] if dates is not None else None


class TournamentCreateRequest(_TournamentDatesRequest):
    name: str = Field(min_length=3, max_length=25, pattern=r"^[A-Za-z0-9][A-Za-z0-9 .,'!?&#():+\-_/]*$")
    description: str | None = Field(default=None, max_length=200)
    cover_url: str | None = Field(default=None, max_length=512)
    visibility: str = Field(default="invite_only", pattern="^(public|invite_only)$")
    # Runtime validation is performed at the route boundary so malformed
    # credentials can return a generic 422 without FastAPI echoing the raw
    # value in a validation-error payload. Keep the constraints in the schema
    # metadata for clients/OpenAPI while the shared domain validator owns the
    # actual canonicalization.
    invite_code: str | None = Field(
        default=None,
        description="Exactly 10-24 ASCII alphanumeric characters; canonicalized uppercase.",
        json_schema_extra={
            "minLength": 10,
            "maxLength": 24,
            "pattern": r"^[A-Za-z0-9]+$",
        },
    )
    format_slug: str = Field(default="solo", pattern="^solo$")
    allowed_ranks: list[str] = Field(default_factory=list, max_length=len(RANKS))
    max_participants: int | None = Field(default=None, ge=1, le=999_999_999)
    registration_starts_at: datetime | None = None
    registration_closes_at: datetime | None = None
    ready_check_starts_at: datetime | None = None
    ready_check_ends_at: datetime | None = None
    captain_selection_starts_at: datetime | None = None
    match_format: str = Field(default="bo1", pattern="^(bo1|bo3|bo5)$")
    semifinal_format: Literal["bo1", "bo3", "bo5"] | None = None
    final_format: str = Field(default="bo3", pattern="^(bo1|bo3|bo5)$")
    captain_response_deadline_minutes: int | None = Field(default=None, ge=1, le=1440)
    teams_count: int | None = Field(default=None, ge=2, le=8192)

    @field_validator("cover_url")
    @classmethod
    def validate_cover_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized.startswith("/assets/tournament-covers/"):
            raise ValueError("Tournament cover must use a bundled cover template.")
        return normalized

    @field_validator("allowed_ranks")
    @classmethod
    def validate_allowed_ranks(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for rank in value:
            rank_name = str(rank).strip()
            if rank_name not in RANKS:
                raise ValueError("Allowed ranks contain an unsupported rank.")
            if rank_name not in normalized:
                normalized.append(rank_name)
        return normalized

    @field_validator(
        "registration_starts_at",
        "registration_closes_at",
        "ready_check_starts_at",
        "ready_check_ends_at",
        "captain_selection_starts_at",
        "starts_at",
    )
    @classmethod
    def validate_scheduled_datetime(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Schedule datetimes must include timezone information.")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_automation_schedule(self) -> "TournamentCreateRequest":
        if self.registration_closes_at is None and self.ready_check_starts_at is not None:
            self.registration_closes_at = self.ready_check_starts_at

        schedule_values = (
            self.registration_closes_at,
            self.ready_check_starts_at,
            self.captain_selection_starts_at,
        )
        provided_count = sum(value is not None for value in schedule_values)
        if provided_count:
            if provided_count != len(schedule_values):
                raise ValueError("Deadlock automation schedule requires ready-check start and team formation start.")
            assert self.ready_check_starts_at is not None
            assert self.captain_selection_starts_at is not None
            assert self.registration_closes_at is not None
            if self.ready_check_starts_at < self.registration_closes_at:
                raise ValueError("Ready-check start must be later than or equal to registration close.")
            effective_ready_check_ends_at = self.ready_check_ends_at or self.captain_selection_starts_at
            if effective_ready_check_ends_at <= self.ready_check_starts_at:
                raise ValueError("Team formation start must be later than ready-check start.")
            if effective_ready_check_ends_at - self.ready_check_starts_at < timedelta(minutes=10):
                raise ValueError("Ready-check duration must be at least 10 minutes.")
            if effective_ready_check_ends_at - self.ready_check_starts_at > timedelta(
                seconds=READY_CHECK_MAX_DURATION_SECONDS
            ):
                raise ValueError("Ready-check duration cannot exceed 24 hours.")
            if self.captain_selection_starts_at < effective_ready_check_ends_at:
                raise ValueError("Captain selection cannot start before ready-check ends.")
            self.ready_check_ends_at = effective_ready_check_ends_at

        ordered_dates = [
            ("registration start", self.registration_starts_at),
            ("registration close", self.registration_closes_at),
            ("ready-check start", self.ready_check_starts_at),
            ("ready-check end", self.ready_check_ends_at),
            ("captain selection start", self.captain_selection_starts_at),
            ("tournament start", self.starts_at),
        ]
        previous_label: str | None = None
        previous_value: datetime | None = None
        for label, value in ordered_dates:
            if value is None:
                continue
            if previous_value is not None and value < previous_value:
                raise ValueError(f"{label} must be later than or equal to {previous_label}.")
            previous_label = label
            previous_value = value
        return self


class TournamentResponse(BaseModel):
    id: str
    slug: str
    name: str
    description: str | None
    cover_url: str | None = None
    cover_media: MediaDescriptorResponse | None = None
    visibility: str
    invite_code: str | None = None
    status: str
    format_slug: str
    organizer_user_id: str
    organizer_display_name: str | None = None
    organizer_avatar_url: str | None = None
    organizer_avatar_media: MediaDescriptorResponse | None = None
    participant_count: int = 0
    allowed_ranks: list[str] = Field(default_factory=list)
    max_participants: int | None = None
    has_locked_deadlock_roster: bool = False
    current_user_participant_status: str | None = None
    current_user_team_id: str | None = None
    current_user_is_substitute: bool = False
    registration_starts_at: datetime | None = None
    registration_closes_at: datetime | None = None
    ready_check_starts_at: datetime | None = None
    ready_check_ends_at: datetime | None = None
    captain_selection_starts_at: datetime | None = None
    starts_at: datetime | None = None
    ends_on: date | None = None
    match_format: str = "bo1"
    semifinal_format: str | None = None
    final_format: str = "bo3"
    captain_response_deadline_minutes: int | None = None
    teams_count: int | None = None
    automation_ready_check_started_at: datetime | None = None
    automation_ready_check_closed_at: datetime | None = None
    automation_captain_round_started_at: datetime | None = None
    automation_captain_round_finalized_at: datetime | None = None
    automation_assignment_generated_at: datetime | None = None
    automation_last_error: str | None = None
    automation_failure_count: int = 0
    automation_retry_after: datetime | None = None
    created_at: datetime
    available_next_statuses: list[str] = Field(default_factory=list)
    state_version: int | None = None


class TournamentCardResponse(BaseModel):
    """Small projection used by public and personal tournament catalogues."""

    id: str
    slug: str
    name: str
    cover_url: str | None = None
    cover_media: MediaDescriptorResponse | None = None
    visibility: str
    status: str
    format_slug: str
    organizer_user_id: str
    organizer_display_name: str | None = None
    organizer_avatar_url: str | None = None
    organizer_avatar_media: MediaDescriptorResponse | None = None
    participant_count: int = 0
    allowed_ranks: list[str] = Field(default_factory=list)
    max_participants: int | None = None
    current_user_participant_status: str | None = None
    registration_starts_at: datetime | None = None
    registration_closes_at: datetime | None = None
    starts_at: datetime | None = None
    ends_on: date | None = None
    teams_count: int | None = None
    created_at: datetime


class TournamentStatusUpdateRequest(BaseModel):
    status: str = Field(
        pattern="^(registration_open|registration_closed|in_progress|completed|cancelled)$"
    )


class TournamentParticipantJoinRequest(BaseModel):
    entry_type: str = Field(default="solo", pattern="^solo$")
    team_name: None = None
    invite_code: str | None = Field(default=None, min_length=6, max_length=64)


class TournamentParticipantManageRequest(BaseModel):
    user_email: EmailStr = Field(max_length=254)
    entry_type: str = Field(default="solo", pattern="^solo$")
    team_name: None = None


class TournamentParticipantModerationRequest(BaseModel):
    status: str = Field(
        pattern="^(registered|confirmed|checked_in|withdrawn|disqualified)$"
    )
    moderation_note: str | None = Field(default=None, max_length=1000)


class TournamentParticipantResponse(BaseModel):
    id: str
    tournament_id: str
    user_id: str
    display_name: str
    status: str
    entry_type: str
    team_name: str | None
    created_at: datetime


class TournamentParticipantManagementResponse(TournamentParticipantResponse):
    moderation_note: str | None
    moderated_at: datetime | None
    moderated_by_user_id: str | None


class TournamentDeadlockReadyVoteRequest(BaseModel):
    choice: str = Field(pattern="^(yes|no)$")


class TournamentDeadlockReadyVoteResponse(BaseModel):
    round_id: int
    tournament_id: str
    status: str
    eligible_participant_count: int
    current_user_choice: str
    changed: bool
    server_received_at: datetime


class TournamentDeadlockReadyRoundResponse(BaseModel):
    id: int
    tournament_id: str
    status: str
    eligible_participant_count: int
    ready_count: int
    declined_count: int
    initiated_by_user_id: str | None
    created_at: datetime
    closed_at: datetime | None
    current_user_choice: str | None = None


class TournamentDeadlockReadyCheckStateResponse(BaseModel):
    active_round: TournamentDeadlockReadyRoundResponse | None = None
    latest_round: TournamentDeadlockReadyRoundResponse | None = None
    state_version: int | None = None


class TournamentDeadlockCaptainPreviewCandidateResponse(BaseModel):
    user_id: str
    display_name: str
    rank: str
    subrank: int
    playtime: str
    captain_priority: str | None
    captain_priority_bucket: int
    strength: float
    projected_team_id: str | None


class TournamentDeadlockCaptainPreviewResponse(BaseModel):
    teams_count: int
    source_ready_round_id: int | None
    ready_player_count: int
    candidates: list[TournamentDeadlockCaptainPreviewCandidateResponse] = Field(default_factory=list)


class TournamentDeadlockCaptainRoundStartRequest(BaseModel):
    teams_count: int | None = Field(default=None, ge=2, le=8192)


class TournamentDeadlockCaptainRoundRespondRequest(BaseModel):
    decision: str = Field(pattern="^(accept|decline)$")


class TournamentDeadlockCaptainEntryResponse(BaseModel):
    user_id: str
    display_name: str
    rank: str | None
    subrank: int | None
    playtime: str | None
    captain_priority: str | None
    captain_priority_bucket: int | None
    strength: float | None
    offer_order: int
    state: str
    assigned_team_id: str | None
    responded_at: datetime | None
    updated_at: datetime


class TournamentDeadlockCaptainRoundResponse(BaseModel):
    id: int
    tournament_id: str
    source_ready_round_id: int
    teams_count: int
    status: str
    candidate_count: int
    accepted_count: int
    offered_count: int
    declined_count: int
    queued_count: int
    assigned_count: int
    initiated_by_user_id: str | None
    created_at: datetime
    closed_at: datetime | None
    finalized_at: datetime | None
    can_finalize: bool
    current_user_entry: TournamentDeadlockCaptainEntryResponse | None = None
    entries: list[TournamentDeadlockCaptainEntryResponse] = Field(default_factory=list)


class TournamentDeadlockCaptainRoundStateResponse(BaseModel):
    active_round: TournamentDeadlockCaptainRoundResponse | None = None
    latest_round: TournamentDeadlockCaptainRoundResponse | None = None


class TournamentDeadlockAutoAssignmentPlayerResponse(BaseModel):
    user_id: str
    username: str | None
    rank: str
    subrank: int
    playtime: str | None
    strength: float
    pool: list[str]
    roles: list[str]


class TournamentDeadlockAutoAssignmentCaptainResponse(TournamentDeadlockAutoAssignmentPlayerResponse):
    assigned_role: str


class TournamentDeadlockAutoAssignmentSlotResponse(BaseModel):
    slot_number: int
    allowed_roles: list[str]
    desired_heroes: list[str]
    assigned_player: TournamentDeadlockAutoAssignmentPlayerResponse
    assigned_role: str
    matched_desired_heroes: list[str]
    desired_match_count: int
    role_match: bool


class TournamentDeadlockAutoAssignmentTeamResponse(BaseModel):
    team_id: str
    starter_strength: float
    starter_average_strength: float
    captain: TournamentDeadlockAutoAssignmentCaptainResponse
    starter_slots: list[TournamentDeadlockAutoAssignmentSlotResponse] = Field(default_factory=list)
    reserve_slot: TournamentDeadlockAutoAssignmentSlotResponse | None = None


class TournamentDeadlockAutoAssignmentOptimizationSummaryResponse(BaseModel):
    threshold: float
    spread_percent: float
    mad_percent: float
    std_percent: float
    candidate_pool_size: int
    selected_player_count: int
    source: str
    pool_step: float | None
    role_rescue_used: bool
    accepted_swap_moves: int
    accepted_replacement_moves: int
    accepted_hierarchy_moves: int
    stage: int | None


class TournamentDeadlockAutoAssignmentPreferenceMetricsResponse(BaseModel):
    starter_slots_total: int
    starter_preference_slots_total: int
    starter_role_restricted_slots_total: int
    starter_role_match_count: int
    starter_role_match_rate_percent: float
    starter_desired_slots_total: int
    starter_desired_slots_with_any_match: int
    starter_desired_slot_hit_rate_percent: float
    starter_desired_heroes_requested_total: int
    starter_desired_heroes_hit_total: int
    starter_desired_hero_hit_rate_percent: float
    starter_preference_slots_fully_honored: int
    starter_preference_slots_fully_honored_rate_percent: float
    reserve_slots_total: int
    reserve_desired_slots_total: int
    reserve_desired_slots_with_any_match: int


class TournamentDeadlockAutoAssignmentRunResponse(BaseModel):
    id: str
    tournament_id: str
    source_captain_round_id: int
    source_ready_round_id: int
    created_by_user_id: str | None
    status: str
    published_at: datetime | None
    published_by_user_id: str | None
    locked_at: datetime | None
    locked_by_user_id: str | None
    summary_text: str
    teams: list[TournamentDeadlockAutoAssignmentTeamResponse] = Field(default_factory=list)
    optimization_summary: TournamentDeadlockAutoAssignmentOptimizationSummaryResponse
    preference_metrics: TournamentDeadlockAutoAssignmentPreferenceMetricsResponse
    candidate_pool_user_ids: list[str] = Field(default_factory=list)
    leftover_user_ids: list[str] = Field(default_factory=list)
    is_stale: bool = False
    stale_reasons: list[str] = Field(default_factory=list)
    created_at: datetime


class TournamentDeadlockAutoAssignmentStateResponse(BaseModel):
    latest_run: TournamentDeadlockAutoAssignmentRunResponse | None = None
    published_run: TournamentDeadlockAutoAssignmentRunResponse | None = None


class TournamentDeadlockAutoAssignmentJobResponse(BaseModel):
    task_id: str
    status: str = "queued"


class PlayerTournamentCommitmentResponse(BaseModel):
    id: str
    tournament_id: str
    tournament_slug: str
    tournament_name: str
    assignment_run_id: str
    team_id: str
    team_name: str
    activated_at: datetime


class TournamentRegistrationPreview(BaseModel):
    user_id: str
    avatar_url: str | None


class TournamentWorkspaceResponse(BaseModel):
    tournament: TournamentResponse
    # Captured by the same HTTP response that carries the schedule. The web
    # client uses it as the origin of a monotonic, server-relative timer.
    server_time: datetime
    current_user: UserResponse | None = None
    current_user_active_commitment: PlayerTournamentCommitmentResponse | None = None
    participants: list[TournamentParticipantResponse] = Field(default_factory=list)
    registration_preview: list[TournamentRegistrationPreview] = Field(default_factory=list, max_length=6)
    participants_total: int = 0
    participants_limit: int = 0
    participants_offset: int = 0
    participants_has_more: bool = False
    participants_available: bool = False
    bracket: TournamentBracketResponse | None = None
    ready_check: TournamentDeadlockReadyCheckStateResponse | None = None
    auto_assignment: TournamentDeadlockAutoAssignmentStateResponse | None = None
    state_version: int | None = None


class DeadlockDreamSlotUpdateRequest(BaseModel):
    allowed_roles: list[str] = Field(default_factory=list, max_length=4)
    desired_heroes: list[str] = Field(default_factory=list, max_length=5)


class DeadlockDreamSlotBulkItemRequest(DeadlockDreamSlotUpdateRequest):
    slot_number: int = Field(ge=1, le=6)


class DeadlockDreamSlotsBulkUpdateRequest(BaseModel):
    slots: list[DeadlockDreamSlotBulkItemRequest] = Field(default_factory=list, max_length=6)


class DeadlockDreamSlotResponse(BaseModel):
    user_id: str
    slot_number: int
    allowed_roles: list[str]
    desired_heroes: list[str]
    updated_at: datetime | None = None


class StatsRankDistributionItemResponse(BaseModel):
    rank: str
    count: int


class PlatformStatsOverviewResponse(BaseModel):
    total_tournaments: int
    completed_tournaments: int
    active_upcoming_tournaments: int
    registered_participants: int
    completed_matches: int
    deadlock_profiles_total: int
    registered_participants_with_deadlock_profile: int
    deadlock_profile_coverage_percent: float
    deadlock_rank_distribution: list[StatsRankDistributionItemResponse] = Field(default_factory=list)


class TournamentProfileResponse(BaseModel):
    """Profile fields intentionally shared with tournament participants.

    Account contact email remains private. Steam ID is deliberately visible
    within the tournament profile scope.
    """

    model_config = ConfigDict(from_attributes=True)

    user_id: str
    display_name: str
    handle: str | None
    avatar_url: str | None
    banner_url: str | None
    banner_removed: bool = False  # Shared cache entries from before 0061 omit this field.
    avatar_media: MediaDescriptorResponse | None = None
    banner_media: MediaDescriptorResponse | None = None
    bio: str | None
    region: str | None
    steam_id: str | None
    steam_linked: bool = False
    discord_account: str | None
    telegram_account: str | None = None
    team_avatar_media: MediaDescriptorResponse | None = None
    captain_team_name: str | None = None
    updated_at: datetime


class TournamentScopedProfileResponse(BaseModel):
    profile: TournamentProfileResponse
    deadlock_profile: DeadlockProfileResponse | None = None
    gameplay_frozen: bool = False


class TournamentInviteCreateRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)
    max_uses: int = Field(default=1, ge=1, le=500)
    expires_at: datetime | None = None


class TournamentInviteCodeAvailabilityResponse(BaseModel):
    code: str
    available: bool


class TournamentInviteClaimRequest(BaseModel):
    code: str = Field(min_length=6, max_length=64)
    entry_type: str = Field(default="solo", pattern="^solo$")
    team_name: None = None


class TournamentInviteResponse(BaseModel):
    """Invite metadata with non-authoritative legacy usage counters.

    Read-only bearer access is unlimited and non-consuming; ``max_uses``,
    ``use_count`` and ``remaining_uses`` are retained only for compatibility
    with existing clients and do not grant or deny access.
    """

    id: str
    tournament_id: str
    code: str
    note: str | None
    max_uses: int
    use_count: int
    remaining_uses: int
    expires_at: datetime | None
    revoked_at: datetime | None
    last_claimed_by_user_id: str | None
    last_claimed_at: datetime | None
    created_at: datetime
    is_active: bool


class TournamentInviteRedeemResponse(BaseModel):
    tournament: TournamentResponse
    participant: TournamentParticipantResponse | None = None
    invite: TournamentInviteResponse


class TournamentMatchCreateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=120)
    round_number: int = Field(default=1, ge=1, le=64)
    sequence_number: int = Field(default=1, ge=1, le=512)
    home_label: str = Field(min_length=2, max_length=120)
    away_label: str = Field(min_length=2, max_length=120)
    scheduled_at: datetime | None = None


class TournamentMatchStatusUpdateRequest(BaseModel):
    status: str = Field(pattern="^(scheduled|live|cancelled)$")
    expected_revision: int | None = Field(default=None, ge=0)


class TournamentMatchScheduleUpdateRequest(BaseModel):
    scheduled_at: AwareDatetime | None = None
    inherit_round: bool = Field(default=False, strict=True)
    expected_revision: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def require_inheritance_revision(self) -> "TournamentMatchScheduleUpdateRequest":
        if self.inherit_round and self.expected_revision is None:
            raise ValueError("Inheriting a round schedule requires the bracket revision.")
        return self


class TournamentRoundScheduleUpdateRequest(BaseModel):
    scheduled_at: AwareDatetime | None
    keep_overrides: bool = Field(default=True, strict=True)
    expected_revision: int = Field(ge=0, strict=True)


class TournamentMatchReportRequest(BaseModel):
    home_score: int = Field(ge=0, le=99, strict=True)
    away_score: int = Field(ge=0, le=99, strict=True)
    series_score: bool = Field(default=False, strict=True)
    note: str | None = Field(default=None, max_length=1000)
    expected_revision: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def require_series_revision(self) -> "TournamentMatchReportRequest":
        if self.series_score and self.expected_revision is None:
            raise ValueError("Series scores require the bracket revision.")
        return self


class TournamentMatchResponse(BaseModel):
    id: str
    tournament_id: str
    title: str | None
    round_number: int
    sequence_number: int
    home_label: str
    away_label: str
    home_team_id: str | None = None
    away_team_id: str | None = None
    winner_team_id: str | None = None
    home_source_match_id: str | None = None
    away_source_match_id: str | None = None
    scheduled_at: datetime | None
    status: str
    home_score: int | None
    away_score: int | None
    winner_side: str | None
    report_note: str | None
    reported_by_user_id: str | None
    reported_at: datetime | None
    created_at: datetime
    available_next_statuses: list[str] = Field(default_factory=list)


class TournamentBracketTeamMemberResponse(BaseModel):
    user_id: str
    handle: str
    avatar_url: str | None = None
    rank: str | None = None
    subrank: int | None = None
    is_captain: bool = False
    is_substitute: bool = False
    roles: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    heroes: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)


class TournamentBracketTeamResponse(BaseModel):
    id: str
    name: str
    seed: int | None = None
    starter_strength: float | None = None
    starter_average_strength: float | None = None
    captain_id: str | None = None
    color: str | None = None
    emblem: str | None = None
    members: list[TournamentBracketTeamMemberResponse] = Field(default_factory=list)


class TournamentBracketMatchResponse(BaseModel):
    id: str
    round_number: int
    match_order: int
    sequence_number: int
    team_a_id: str | None = None
    team_b_id: str | None = None
    home_label: str
    away_label: str
    score_a: int | None = None
    score_b: int | None = None
    home_score: int | None = None
    away_score: int | None = None
    winner_team_id: str | None = None
    winner_side: str | None = None
    home_source_match_id: str | None = None
    away_source_match_id: str | None = None
    status: str
    match_format: str
    ready: bool
    scheduled_at: datetime | None = None
    round_scheduled_at: datetime | None = None
    schedule_override: bool = False


class TournamentBracketCapabilitiesResponse(BaseModel):
    """Authoritative actions available for the current tournament viewer."""

    can_manage: bool = False
    can_schedule_matches: bool = False
    can_report_matches: bool = False


class TournamentBracketResponse(BaseModel):
    tournament_id: str
    tournament_status: Literal[
        "registration_open",
        "registration_closed",
        "in_progress",
        "completed",
        "cancelled",
    ]
    status: str
    revision: int = 0
    can_manage: bool = False
    capabilities: TournamentBracketCapabilitiesResponse = Field(
        default_factory=TournamentBracketCapabilitiesResponse,
    )
    teams: list[TournamentBracketTeamResponse] = Field(default_factory=list)
    matches: list[TournamentBracketMatchResponse] = Field(default_factory=list)


class AuditLogResponse(BaseModel):
    id: int
    action: str
    subject_type: str
    subject_id: str | None
    payload: dict[str, Any]
    created_at: datetime


class AdminAuditLogResponse(AuditLogResponse):
    actor_user_id: str | None = None
    actor_display_name: str | None = None
    actor_email: EmailStr | None = None
    actor_kind: Literal["user", "deleted_user", "system", "unknown"] = "unknown"
    subject_slug: str | None = None
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)


class AdminAuditLogExportItem(BaseModel):
    id: int
    action: str
    subject_type: str
    subject_id: str | None = None
    subject_slug: str | None = None
    actor_user_id: str | None = None
    actor_kind: Literal["user", "deleted_user", "system", "unknown"]
    created_at: datetime
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)


class AdminAuditLogExportResponse(BaseModel):
    items: list[AdminAuditLogExportItem]
    total: int


class AdminOverviewResponse(BaseModel):
    users_total: int
    tournaments_total: int
    tournaments_attention_total: int = 0
    audit_events_total: int
    preprod_test_runs_total: int = 0
    preprod_test_users_total: int = 0
    analytics: "AdminAnalyticsResponse | None" = None


class AdminAnalyticsBucketResponse(BaseModel):
    key: str
    count: int
    percentage: float = 0.0


class AdminAnalyticsActivityPointResponse(BaseModel):
    date: date
    users: int = 0
    tournaments: int = 0
    participants: int = 0
    matches: int = 0
    audit_events: int = 0


class AdminAnalyticsResponse(BaseModel):
    """Read-only aggregate telemetry for the protected operations console."""

    generated_at: datetime
    users_total: int = 0
    active_users: int = 0
    verified_users: int = 0
    steam_linked_users: int = 0
    player_profiles_total: int = 0
    deadlock_profiles_total: int = 0
    tournaments_total: int = 0
    active_tournaments: int = 0
    completed_tournaments: int = 0
    tournaments_attention_total: int = 0
    tournaments_critical_attention_total: int = 0
    public_tournaments: int = 0
    invite_only_tournaments: int = 0
    average_active_participants_per_tournament: float = 0.0
    participants_total: int = 0
    active_participants: int = 0
    assigned_participants: int = 0
    unassigned_participants: int = 0
    participant_profile_coverage_percent: float = 0.0
    teams_total: int = 0
    rostered_members_total: int = 0
    locked_rosters: int = 0
    matches_total: int = 0
    scheduled_matches: int = 0
    live_matches: int = 0
    completed_matches: int = 0
    cancelled_matches: int = 0
    assignment_runs_total: int = 0
    current_assignment_runs: int = 0
    ready_rounds_total: int = 0
    active_ready_rounds: int = 0
    captain_rounds_total: int = 0
    active_captain_rounds: int = 0
    automation_failures_total: int = 0
    tournaments_with_automation_failures: int = 0
    audit_events_total: int = 0
    audit_events_24h: int = 0
    audit_events_7d: int = 0
    preprod_test_runs_total: int = 0
    preprod_test_users_total: int = 0
    user_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    tournament_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    tournament_visibility_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    participant_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    match_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    assignment_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    ready_round_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    captain_round_status_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    rank_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    active_participant_rank_distribution: list[AdminAnalyticsBucketResponse] = Field(default_factory=list)
    activity: list[AdminAnalyticsActivityPointResponse] = Field(default_factory=list)


class AdminTournamentResponse(TournamentResponse):
    match_count: int = 0
    latest_round_number: int | None = None
    unfinished_match_count: int = 0
    completed_match_count: int = 0
    cancelled_match_count: int = 0
    admin_override_warning: str | None = None
    admin_recovery_hint: str | None = None
    attention_reasons: list[
        Literal[
            "invite_only_visibility",
            "unfinished_matches",
            "automation_failure",
            "locked_roster_lifecycle_mismatch",
            "completed_without_matches",
        ]
    ] = Field(default_factory=list)
    attention_severity: Literal["critical", "informational"] | None = None


class AdminTournamentOverrideRequest(_TournamentDatesRequest):
    status: str | None = Field(
        default=None,
        pattern="^(registration_open|registration_closed|in_progress|completed|cancelled)$",
    )
    visibility: str | None = Field(default=None, pattern="^(public|invite_only)$")
    registration_closes_at: datetime | None = None
    ready_check_starts_at: datetime | None = None
    ready_check_ends_at: datetime | None = None
    captain_selection_starts_at: datetime | None = None
    note: str | None = Field(default=None, max_length=1000)

    def rescheduled_end(self, starts_at: datetime | None, ends_on: date | None) -> date | None:
        # Older schedulers cannot submit an end date. Preserve the existing
        # calendar duration when moving an event through those clients.
        new_end = self.effective_ends_on
        if "ends_on" in self.model_fields_set or new_end is None:
            return new_end
        previous = tournament_dates(starts_at, ends_on)
        if previous is None:
            return new_end
        return new_end + (previous[1] - previous[0])

    @field_validator(
        "registration_closes_at",
        "ready_check_starts_at",
        "ready_check_ends_at",
        "captain_selection_starts_at",
        "starts_at",
    )
    @classmethod
    def validate_override_datetime(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Schedule datetimes must include timezone information.")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_registration_reopen_schedule(self) -> "AdminTournamentOverrideRequest":
        schedule = (
            self.registration_closes_at,
            self.ready_check_starts_at,
            self.ready_check_ends_at,
            self.captain_selection_starts_at,
            self.starts_at,
        )
        if self.status == "registration_open":
            if any(value is None for value in schedule):
                raise ValueError(
                    "Opening registration requires new registration close, ready-check start/end, "
                    "captain selection, and tournament start dates."
                )
            ordered = [value for value in schedule if value is not None]
            if any(right <= left for left, right in zip(ordered, ordered[1:])):
                raise ValueError("New tournament workflow dates must be strictly increasing.")
            assert self.ready_check_starts_at is not None
            assert self.ready_check_ends_at is not None
            if self.ready_check_ends_at - self.ready_check_starts_at < timedelta(minutes=10):
                raise ValueError("Ready-check duration must be at least 10 minutes.")
            if self.ready_check_ends_at - self.ready_check_starts_at > timedelta(
                seconds=READY_CHECK_MAX_DURATION_SECONDS
            ):
                raise ValueError("Ready-check duration cannot exceed 24 hours.")
        elif any(value is not None for value in schedule) or "ends_on" in self.model_fields_set:
            raise ValueError("Workflow dates can be changed only while opening registration.")
        return self


class AdminTournamentDeleteRequest(BaseModel):
    confirmation_name: str = Field(min_length=1, max_length=120)
    note: str = Field(min_length=3, max_length=1000)


class AdminRosterMemberResponse(BaseModel):
    id: str
    user_id: str
    display_name: str
    handle: str | None = None
    participant_status: str | None = None
    slot_number: int
    roster_role: Literal["captain", "starter", "substitute"]
    assigned_role: str | None = None
    strength: float
    rank: str | None = None
    subrank: int | None = None


class AdminRosterTeamResponse(BaseModel):
    id: str
    team_key: str
    name: str
    captain_user_id: str | None = None
    starter_strength: float
    starter_average_strength: float
    members: list[AdminRosterMemberResponse] = Field(default_factory=list)


class AdminRosterUnassignedParticipantResponse(BaseModel):
    participant_id: str
    user_id: str
    display_name: str
    handle: str | None = None
    status: str | None = None
    rank: str | None = None
    subrank: int | None = None
    playtime: str | None = None
    strength: float | None = None


class AdminRosterBracketResponse(BaseModel):
    exists: bool = False
    revision: int = 0
    match_count: int = 0
    started_count: int = 0
    completed_count: int = 0


class AdminRosterCapabilitiesResponse(BaseModel):
    can_add_player: bool = False
    can_remove_player: bool = False
    can_move_player: bool = False
    can_replace_player: bool = False
    can_change_captain: bool = False
    requires_override: bool = False
    can_override: bool = False
    blocked_reason: str | None = None


class AdminRosterResponse(BaseModel):
    tournament_id: str
    tournament_slug: str
    tournament_status: Literal[
        "registration_open",
        "registration_closed",
        "in_progress",
        "completed",
        "cancelled",
    ]
    active_participant_count: int = 0
    state_version: int
    source_assignment_run_id: str | None = None
    source_assignment_status: str | None = None
    locked: bool = False
    manually_modified: bool = False
    last_modified_at: datetime | None = None
    bracket: AdminRosterBracketResponse = Field(default_factory=AdminRosterBracketResponse)
    teams: list[AdminRosterTeamResponse] = Field(default_factory=list)
    unassigned_participants: list[AdminRosterUnassignedParticipantResponse] = Field(
        default_factory=list
    )
    capabilities: AdminRosterCapabilitiesResponse = Field(
        default_factory=AdminRosterCapabilitiesResponse
    )


class AdminRosterMutationRequest(BaseModel):
    expected_state_version: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=1000)
    override: bool = False


class AdminRosterAddPlayerRequest(AdminRosterMutationRequest):
    team_key: str = Field(min_length=1, max_length=20)
    user_id: str = Field(min_length=1, max_length=36)
    slot_number: int = Field(ge=1, le=6)
    assigned_role: Literal["Carry", "Semi-Carry", "Support", "Semi-Support"] | None = None


class AdminRosterRemovePlayerRequest(AdminRosterMutationRequest):
    team_key: str = Field(min_length=1, max_length=20)
    user_id: str = Field(min_length=1, max_length=36)


class AdminRosterMovePlayerRequest(AdminRosterMutationRequest):
    team_key: str = Field(min_length=1, max_length=20)
    user_id: str = Field(min_length=1, max_length=36)
    destination_team_key: str = Field(min_length=1, max_length=20)
    destination_slot: int = Field(ge=1, le=6)


class AdminRosterReplacePlayerRequest(AdminRosterMutationRequest):
    team_key: str = Field(min_length=1, max_length=20)
    slot_number: int = Field(ge=0, le=6)
    replacement_user_id: str = Field(min_length=1, max_length=36)
    assigned_role: Literal["Carry", "Semi-Carry", "Support", "Semi-Support"] | None = None


class AdminRosterChangeCaptainRequest(AdminRosterMutationRequest):
    team_key: str = Field(min_length=1, max_length=20)
    user_id: str = Field(min_length=1, max_length=36)
    assigned_role: Literal["Carry", "Semi-Carry", "Support", "Semi-Support"] | None = None


class AdminPreprodTestRunResponse(BaseModel):
    marker: str
    status: str
    origin: str | None = None
    requested_users: int = 0
    created_users: int = 0
    tournaments_created: int = 0
    active_participants: int = 0
    teams_count: int = 0
    matches_count: int = 0
    report_path: str | None = None
    report: dict[str, Any] = Field(default_factory=dict)
    cleanup_state: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AdminPreprodCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: Literal["DELETE_TEST_DATA", "DELETE_ALL_PREPROD_TEST_DATA"]
    note: str = Field(min_length=3, max_length=500)
    scope_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class AdminPreprodCleanupPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["all", "marker"]
    marker: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_scope_marker(self) -> "AdminPreprodCleanupPreviewRequest":
        if self.scope == "marker" and not self.marker:
            raise ValueError("marker is required for marker cleanup preview")
        if self.scope == "all" and self.marker is not None:
            raise ValueError("marker is not valid for all-run cleanup preview")
        return self


class AdminPreprodCleanupCapabilitiesResponse(BaseModel):
    can_cleanup: bool = False


class AdminPreprodCleanupPreviewResponse(BaseModel):
    scope: Literal["all", "marker"]
    marker: str | None = None
    scope_fingerprint: str
    markers: list[str] = Field(default_factory=list)
    capabilities: AdminPreprodCleanupCapabilitiesResponse = Field(
        default_factory=AdminPreprodCleanupCapabilitiesResponse
    )
    runs_count: int = 0
    users_count: int = 0
    tournaments_count: int = 0
    participants_count: int = 0
    active_participants_count: int = 0
    teams_count: int = 0
    team_members_count: int = 0
    matches_count: int = 0
    audit_logs_count: int = 0


class AdminTournamentTestCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=3, max_length=110)
    visibility: Literal["public", "invite_only"]
    format_slug: Literal["solo"] = "solo"


class AdminTournamentTestPlayersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int = Field(ge=1, le=50)


class AdminTournamentTestDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_name: str = Field(min_length=3, max_length=120)


class AdminTournamentTestCountsResponse(BaseModel):
    human_active: int = 0
    human_ready_yes: int = 0
    fake_total: int = 0
    fake_ready_yes: int = 0
    required_slots: int = 0
    teams_count: int = 0
    teams_locked: int = 0
    assigned_humans: int = 0
    filler_needed: int = 0


class AdminTournamentTestCapabilitiesResponse(BaseModel):
    can_add_fake_players: bool = False
    can_start_ready_check: bool = False
    can_close_ready_check: bool = False
    can_generate_teams: bool = False
    can_delete: bool = True


class AdminTournamentTestBlockerResponse(BaseModel):
    code: Literal[
        "insufficient_fillers",
        "too_many_humans",
        "human_profiles_missing",
        "human_assignment_failed",
        "fake_users_have_external_references",
    ]
    required: int | None = None
    available: int | None = None
    filler_needed: int | None = None


class AdminTournamentTestResponse(BaseModel):
    id: str
    slug: str
    name: str
    visibility: Literal["public", "invite_only"]
    status: str
    stage: Literal[
        "registration_open",
        "registration_closed",
        "ready_check_active",
        "ready_check_closed",
        "teams_locked",
    ]
    is_test_fixture: Literal[True] = True
    join_code: str
    counts: AdminTournamentTestCountsResponse
    capabilities: AdminTournamentTestCapabilitiesResponse
    blockers: list[AdminTournamentTestBlockerResponse] = Field(default_factory=list)
    cleanup_blocked_reason: str | None = None


class AdminTournamentTestGenerateResponse(AdminTournamentTestResponse):
    assignment_run_id: str
    assignment_status: Literal["locked"] = "locked"
    teams: list[dict[str, Any]] = Field(default_factory=list)
    bracket_match_count: int = 0


class AdminPreprodCleanupResponse(BaseModel):
    ok: bool
    runs_updated: int = 0
    tournaments_deleted: int = 0
    users_deleted: int = 0
    audit_logs_deleted: int = 0
    markers: list[str] = Field(default_factory=list)
    remaining_users: int = 0
    remaining_tournaments: int = 0
