export type PlatformUser = {
  id: string;
  email: string | null;
  display_name: string;
  status: string;
  created_at: string;
  roles: string[];
  can_create_public_tournaments: boolean;
  public_tournament_credits?: number;
  private_tournament_credits?: number;
  private_tournament_monthly_remaining?: number;
  private_tournament_monthly_limit?: number;
  avatar_url?: string | null;
  avatar_media?: PlatformMediaDescriptor | null;
  steam_id?: string | null;
  steam_linked?: boolean;
  has_password?: boolean;
  can_unlink_steam?: boolean;
  tournament_banned?: boolean;
  capabilities?: {
    can_change_admin_role?: boolean;
  };
};

export type PlatformAuthBootstrap = Pick<
  PlatformUser,
  | "id"
  | "email"
  | "display_name"
  | "status"
  | "created_at"
  | "roles"
  | "can_create_public_tournaments"
  | "public_tournament_credits"
  | "private_tournament_credits"
  | "avatar_url"
  | "avatar_media"
>;

export type PlatformAuthSessionResponse = {
  user: PlatformUser;
  expires_at: string;
};

export type PlatformAuthSecurityConfig = {
  public_registration_enabled: boolean;
  email_verification_required: boolean;
  turnstile_mode: "off" | "always" | "adaptive";
  turnstile_site_key: string | null;
  steam_login_enabled?: boolean;
  google_login_enabled?: boolean;
};

export type PlatformMediaVariant = {
  name: string;
  width: number;
  height: number;
  byte_size: number;
  url: string;
};

export type PlatformMediaDescriptor = {
  asset_id: string;
  purpose: "profile_avatar" | "profile_banner" | "tournament_banner" | string;
  status: "pending" | "processing" | "ready" | "failed" | "replaced" | "deleted" | string;
  error_code: string | null;
  variants: PlatformMediaVariant[];
};

export type PlatformMediaAccepted = {
  asset_id: string;
  status: string;
  status_url: string;
};

export type PlatformMediaDeleteAccepted = {
  asset_id: string | null;
  status: "cleanup_pending" | "deleted";
};

export type PlatformAuthRegistrationResponse = {
  user: PlatformUser | null;
  expires_at: string | null;
  verification_required: boolean;
  retry_after_seconds?: number;
};

export type PlatformHomePatch = {
  id: string;
  title: string;
  excerpt: string;
  published_at: string;
  url: string;
};

export type PlatformHomeVideo = {
  id: string;
  title: string;
  published_at: string;
  url: string;
  thumbnail_url: string;
};

export type PlatformHomeContent = {
  patches: PlatformHomePatch[];
  videos: PlatformHomeVideo[];
  generated_at: string;
  patches_available: boolean;
  videos_available: boolean;
};

export type PlatformDeadlockGameAsset = {
  name: string;
  draft_id?: string | null;
  image_url: string;
  image_candidates?: string[];
  source_available: boolean;
};

export type PlatformDeadlockGameAssets = {
  heroes: PlatformDeadlockGameAsset[];
  ranks: PlatformDeadlockGameAsset[];
};

export type PlatformPatchAbilityStatType =
  | "duration"
  | "distance"
  | "percent"
  | "rate"
  | "count"
  | "healing"
  | "restoration"
  | "scalar"
  | "scale"
  | "scale_multiplier";

export type PlatformPatchAbilityStatUnit =
  | "seconds"
  | "meters"
  | "percent"
  | "percent_per_second"
  | "count"
  | "health"
  | "stamina"
  | "coefficient"
  | "multiplier"
  | "source_unspecified";

export type PlatformPatchAbilityUpgradeType =
  | "add"
  | "add_to_base"
  | "add_to_scale"
  | "multiply"
  | "multiply_base"
  | "multiply_scale";

export type PlatformPatchAbilityStat = {
  label: string;
  value: string;
  identity?: string | null;
  type?: PlatformPatchAbilityStatType | null;
  unit?: PlatformPatchAbilityStatUnit | null;
  tier?: number | null;
  scaling?: {
    stat: string;
    coefficient: string;
    function: string;
    display?: string;
    label?: string;
  } | null;
  upgrade_type?: PlatformPatchAbilityUpgradeType | null;
};

export type PlatformPatchChangeGroup = {
  heading_index: number;
  description_start: number;
  description_end: number;
};

export type PlatformPatchChangeList = {
  start: number;
  end: number;
  ordered: boolean;
};

export type PlatformPatchAbility = {
  name: string;
  display_name?: string | null;
  description?: string | null;
  presentation_kind?: "balance" | "introduction" | "replacement";
  stats?: PlatformPatchAbilityStat[];
  stats_pending?: boolean;
  icon_url: string | null;
  changes: string[];
  change_groups?: PlatformPatchChangeGroup[];
  change_headings?: number[];
  change_lists?: PlatformPatchChangeList[];
};

export type PlatformPatchReferenceEntity = {
  kind: "hero" | "ability" | "item";
  name: string;
  display_name?: string | null;
  icon_url?: string | null;
  description?: string | null;
};

export type PlatformPatchChangeReference = {
  change_index: number;
  entities: PlatformPatchReferenceEntity[];
};

export type PlatformPatchSection = {
  kind: "general" | "objective" | "item" | "hero";
  title: string;
  hero_name: string | null;
  hero_display_name?: string | null;
  hero_presentation_kind?: "balance" | "introduction" | null;
  mode_name?: string | null;
  hero_image_url?: string | null;
  hero_image_candidates?: string[];
  hero_description?: string | null;
  hero_metadata_pending?: boolean;
  item_name?: string | null;
  item_category?: "weapon" | "vitality" | "spirit" | null;
  item_icon_url?: string | null;
  objective_key?: "urn" | "unstable_rift" | "mid_boss" | null;
  objective_icon_url?: string | null;
  changes: string[];
  change_groups?: PlatformPatchChangeGroup[];
  change_headings?: number[];
  change_lists?: PlatformPatchChangeList[];
  change_references?: PlatformPatchChangeReference[];
  abilities: PlatformPatchAbility[];
};

export type PlatformPatchDetail = {
  id: string;
  title: string;
  published_at: string;
  url: string;
  content: string;
  sections: PlatformPatchSection[];
  canonical_entity_names?: string[];
  hero_metadata_pending?: boolean;
};

export type PlatformProfile = {
  user_id: string;
  account_email?: string | null;
  display_name: string;
  handle: string | null;
  avatar_url: string | null;
  banner_url: string | null;
  banner_removed?: boolean;
  avatar_media?: PlatformMediaDescriptor | null;
  banner_media?: PlatformMediaDescriptor | null;
  bio: string | null;
  contact_email: string | null;
  region: string | null;
  steam_id: string | null;
  discord_account: string | null;
  telegram_account?: string | null;
  show_discord?: boolean;
  show_telegram?: boolean;
  team_avatar_media?: PlatformMediaDescriptor | null;
  captain_team_name?: string | null;
  updated_at: string;
};

export type PlatformDeadlockProfile = {
  user_id: string;
  rank: string;
  subrank: number;
  playtime: string;
  roles: string[];
  pool: string[];
  captain_priority: string | null;
  updated_at: string;
};

export type PlatformAuditLog = {
  id: number;
  action: string;
  subject_type: string;
  subject_id: string | null;
  payload: Record<string, unknown>;
  created_at: string;
  actor_user_id?: string | null;
  actor_kind?: "user" | "deleted_user" | "system" | "unknown";
  actor_display_name?: string | null;
  actor_email?: string | null;
  before?: Record<string, unknown> | null;
  after?: Record<string, unknown> | null;
  subject_slug?: string | null;
};

export type PlatformAdminOverview = {
  users_total: number;
  tournaments_total: number;
  tournaments_attention_total?: number;
  audit_events_total: number;
  preprod_test_runs_total?: number;
  preprod_test_users_total?: number;
  analytics?: PlatformAdminAnalytics | null;
};

export type PlatformAdminAnalyticsBucket = {
  key: string;
  count: number;
  percentage: number;
};

export type PlatformAdminActivityPoint = {
  date: string;
  users: number;
  tournaments: number;
  participants: number;
  matches: number;
  audit_events: number;
};

export type PlatformAdminAnalytics = {
  generated_at: string;
  users_total: number;
  active_users: number;
  verified_users: number;
  steam_linked_users: number;
  player_profiles_total: number;
  deadlock_profiles_total: number;
  tournaments_total: number;
  active_tournaments: number;
  completed_tournaments: number;
  tournaments_attention_total: number;
  tournaments_critical_attention_total?: number;
  public_tournaments: number;
  invite_only_tournaments: number;
  average_active_participants_per_tournament: number;
  participants_total: number;
  active_participants: number;
  assigned_participants: number;
  unassigned_participants: number;
  participant_profile_coverage_percent: number;
  teams_total: number;
  rostered_members_total: number;
  locked_rosters: number;
  matches_total: number;
  scheduled_matches: number;
  live_matches: number;
  completed_matches: number;
  cancelled_matches: number;
  assignment_runs_total: number;
  current_assignment_runs: number;
  ready_rounds_total: number;
  active_ready_rounds: number;
  captain_rounds_total: number;
  active_captain_rounds: number;
  automation_failures_total: number;
  tournaments_with_automation_failures: number;
  audit_events_total: number;
  audit_events_24h: number;
  audit_events_7d: number;
  preprod_test_runs_total: number;
  preprod_test_users_total: number;
  user_status_distribution: PlatformAdminAnalyticsBucket[];
  tournament_status_distribution: PlatformAdminAnalyticsBucket[];
  tournament_visibility_distribution: PlatformAdminAnalyticsBucket[];
  participant_status_distribution: PlatformAdminAnalyticsBucket[];
  match_status_distribution: PlatformAdminAnalyticsBucket[];
  assignment_status_distribution: PlatformAdminAnalyticsBucket[];
  ready_round_status_distribution: PlatformAdminAnalyticsBucket[];
  captain_round_status_distribution: PlatformAdminAnalyticsBucket[];
  rank_distribution: PlatformAdminAnalyticsBucket[];
  active_participant_rank_distribution: PlatformAdminAnalyticsBucket[];
  activity: PlatformAdminActivityPoint[];
};

export type PlatformAdminPreprodTestRun = {
  marker: string;
  status: string;
  origin: string | null;
  requested_users: number;
  created_users: number;
  tournaments_created: number;
  active_participants: number;
  teams_count: number;
  matches_count: number;
  report_path: string | null;
  report: Record<string, unknown>;
  cleanup_state: Record<string, unknown>;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
  updated_at: string;
};

export type PlatformAdminPreprodCleanupResult = {
  ok: boolean;
  runs_updated: number;
  tournaments_deleted: number;
  users_deleted: number;
  audit_logs_deleted: number;
  markers: string[];
  remaining_users: number;
  remaining_tournaments: number;
};

export type PlatformAdminPreprodCleanupPreview = {
  scope: "all" | "marker";
  marker: string | null;
  scope_fingerprint: string;
  capabilities: { can_cleanup: boolean };
  markers: string[];
  runs_count: number;
  users_count: number;
  tournaments_count: number;
  participants_count: number;
  active_participants_count: number;
  teams_count: number;
  team_members_count: number;
  matches_count: number;
  audit_logs_count: number;
};

export type PlatformAdminTournamentTestCounts = {
  human_active: number;
  human_ready_yes: number;
  fake_total: number;
  fake_ready_yes: number;
  required_slots: number;
  teams_count: number;
  teams_locked: number;
  assigned_humans: number;
  filler_needed: number;
};

export type PlatformAdminTournamentTestBlocker = {
  code: string;
  required: number | null;
  available: number | null;
  filler_needed: number | null;
};

export type PlatformAdminTournamentTestCapabilities = {
  can_add_fake_players: boolean;
  can_start_ready_check: boolean;
  can_close_ready_check: boolean;
  can_generate_teams: boolean;
  can_delete: boolean;
};

export type PlatformAdminTournamentTestSession = {
  id: string;
  slug: string;
  name: string;
  visibility: "public" | "invite_only";
  status: string;
  join_code: string;
  is_test_fixture: true;
  stage: "registration_open" | "ready_check_active" | "ready_check_closed" | "teams_locked";
  counts: PlatformAdminTournamentTestCounts;
  capabilities: PlatformAdminTournamentTestCapabilities;
  blockers: PlatformAdminTournamentTestBlocker[];
  cleanup_blocked_reason: string | null;
  assignment_run_id?: string | null;
  bracket_match_count?: number | null;
};

export type PlatformStatsRankBucket = {
  rank: string;
  count: number;
};

export type PlatformStatsOverview = {
  total_tournaments: number;
  completed_tournaments: number;
  active_upcoming_tournaments: number;
  registered_participants: number;
  completed_matches: number;
  deadlock_profiles_total: number;
  registered_participants_with_deadlock_profile: number;
  deadlock_profile_coverage_percent: number;
  deadlock_rank_distribution: PlatformStatsRankBucket[];
};

export type PlatformTournament = {
  id: string;
  slug: string;
  name: string;
  description: string | null;
  cover_url?: string | null;
  cover_media?: PlatformMediaDescriptor | null;
  visibility: string;
  status: string;
  format_slug: string;
  organizer_user_id: string;
  organizer_display_name: string | null;
  organizer_avatar_url?: string | null;
  organizer_avatar_media?: PlatformMediaDescriptor | null;
  participant_count: number;
  max_participants?: number | null;
  allowed_ranks: string[];
  has_locked_deadlock_roster: boolean;
  current_user_participant_status?: string | null;
  current_user_team_id?: string | null;
  current_user_is_substitute?: boolean;
  registration_starts_at?: string | null;
  registration_closes_at?: string | null;
  ready_check_starts_at?: string | null;
  ready_check_ends_at?: string | null;
  captain_selection_starts_at?: string | null;
  starts_at?: string | null;
  ends_on?: string | null;
  match_format?: string;
  semifinal_format?: string;
  final_format?: string;
  captain_response_deadline_minutes?: number | null;
  teams_count?: number | null;
  automation_ready_check_started_at?: string | null;
  automation_ready_check_closed_at?: string | null;
  automation_captain_round_started_at?: string | null;
  automation_captain_round_finalized_at?: string | null;
  automation_assignment_generated_at?: string | null;
  automation_last_error?: string | null;
  automation_failure_count?: number;
  automation_retry_after?: string | null;
  created_at: string;
  available_next_statuses: string[];
};

export type PlatformAdminTournament = PlatformTournament & {
  match_count: number;
  latest_round_number: number | null;
  unfinished_match_count: number;
  completed_match_count: number;
  cancelled_match_count: number;
  admin_override_warning: string | null;
  admin_recovery_hint: string | null;
  attention_reasons?: string[];
  attention_severity?: "critical" | "informational" | null;
};

export type PlatformAdminRosterMember = {
  id: string;
  user_id: string;
  display_name: string;
  handle: string | null;
  participant_status: string | null;
  slot_number: number;
  roster_role: "captain" | "starter" | "substitute";
  assigned_role: string | null;
  strength: number;
  rank: string | null;
  subrank: number | null;
};

export type PlatformAdminRosterTeam = {
  id: string;
  team_key: string;
  name: string;
  captain_user_id: string | null;
  starter_strength: number;
  starter_average_strength: number;
  members: PlatformAdminRosterMember[];
};

export type PlatformAdminRosterUnassignedParticipant = {
  participant_id: string;
  user_id: string;
  display_name: string;
  handle: string | null;
  status: string | null;
  rank: string | null;
  subrank: number | null;
  playtime: string | null;
  strength: number | null;
};

export type PlatformAdminRoster = {
  tournament_id: string;
  tournament_slug: string;
  tournament_status: string;
  active_participant_count: number;
  state_version: number;
  source_assignment_run_id: string | null;
  source_assignment_status: string | null;
  locked: boolean;
  manually_modified: boolean;
  last_modified_at: string | null;
  bracket: {
    exists: boolean;
    revision: number;
    match_count: number;
    started_count: number;
    completed_count: number;
  };
  teams: PlatformAdminRosterTeam[];
  unassigned_participants: PlatformAdminRosterUnassignedParticipant[];
  capabilities: {
    can_add_player: boolean;
    can_remove_player: boolean;
    can_move_player: boolean;
    can_replace_player: boolean;
    can_change_captain: boolean;
    requires_override: boolean;
    can_override: boolean;
    blocked_reason: string | null;
  };
};

export type PlatformAdminTournamentBanReference = {
  participant_id: string;
  tournament_id: string;
  slug: string;
  name: string;
  tournament_status: string;
  participant_status: string;
  effect: string;
  reason: string | null;
  resolution: string | null;
};

export type PlatformAdminTournamentBanState = {
  user_id: string;
  active: boolean;
  reason: string | null;
  created_at: string | null;
  changed_at: string | null;
  actor_user_id: string | null;
  preview_token: string;
  requires_confirmation: boolean;
  active_participation_count: number;
  planned_participations: PlatformAdminTournamentBanReference[];
  remaining_participations: PlatformAdminTournamentBanReference[];
  changed_participations: number;
  capabilities: { can_ban: boolean; can_unban: boolean; blocked_reason: string | null; blocked_reason_code?: string | null };
};

export type PlatformAdminTournamentParticipationBan = {
  active: boolean;
  reason: string | null;
  created_at: string | null;
  actor_user_id: string | null;
};

export type PlatformAdminTournamentParticipant = {
  id: string;
  tournament_id: string;
  user_id: string;
  display_name: string;
  handle: string | null;
  status: string;
  entry_type: string;
  team_name: string | null;
  moderation_note: string | null;
  moderated_at: string | null;
  moderated_by_user_id: string | null;
  created_at: string;
  available_statuses: string[];
  capabilities: { can_remove: boolean; can_change_status: boolean; blocked_reason: string | null; blocked_reason_code?: string | null };
  tournament_participation_ban: PlatformAdminTournamentParticipationBan | null;
};

export type PlatformAdminTournamentParticipantsPage = {
  items: PlatformAdminTournamentParticipant[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  capabilities: { can_add: boolean; blocked_reason: string | null; blocked_reason_code?: string | null };
};

export type PlatformTournamentParticipant = {
  id: string;
  tournament_id: string;
  user_id: string;
  display_name: string;
  status: string;
  entry_type: string;
  team_name: string | null;
  moderation_note: string | null;
  moderated_at: string | null;
  moderated_by_user_id: string | null;
  created_at: string;
};

export type PlatformTournamentDeadlockReadyRound = {
  id: number;
  tournament_id: string;
  status: string;
  eligible_participant_count: number;
  ready_count: number;
  declined_count: number;
  initiated_by_user_id: string | null;
  created_at: string;
  closed_at: string | null;
  current_user_choice: string | null;
};

export type PlatformTournamentDeadlockReadyVote = {
  round_id: number;
  tournament_id: string;
  status: string;
  eligible_participant_count: number;
  current_user_choice: string;
  changed: boolean;
  server_received_at: string;
};

export type PlatformTournamentDeadlockReadyCheckState = {
  active_round: PlatformTournamentDeadlockReadyRound | null;
  latest_round: PlatformTournamentDeadlockReadyRound | null;
  state_version?: number | null;
};

export type PlatformTournamentDeadlockCaptainPreviewCandidate = {
  user_id: string;
  display_name: string;
  rank: string;
  subrank: number;
  playtime: string;
  captain_priority: string | null;
  captain_priority_bucket: number;
  strength: number;
  projected_team_id: string | null;
};

export type PlatformTournamentDeadlockCaptainPreview = {
  teams_count: number;
  source_ready_round_id: number | null;
  ready_player_count: number;
  candidates: PlatformTournamentDeadlockCaptainPreviewCandidate[];
};

export type PlatformTournamentDeadlockCaptainEntry = {
  user_id: string;
  display_name: string;
  rank: string | null;
  subrank: number | null;
  playtime: string | null;
  captain_priority: string | null;
  captain_priority_bucket: number | null;
  strength: number | null;
  offer_order: number;
  state: string;
  assigned_team_id: string | null;
  responded_at: string | null;
  updated_at: string;
};

export type PlatformTournamentDeadlockCaptainRound = {
  id: number;
  tournament_id: string;
  source_ready_round_id: number;
  teams_count: number;
  status: string;
  candidate_count: number;
  accepted_count: number;
  offered_count: number;
  declined_count: number;
  queued_count: number;
  assigned_count: number;
  initiated_by_user_id: string | null;
  created_at: string;
  closed_at: string | null;
  finalized_at: string | null;
  can_finalize: boolean;
  current_user_entry: PlatformTournamentDeadlockCaptainEntry | null;
  entries: PlatformTournamentDeadlockCaptainEntry[];
};

export type PlatformTournamentDeadlockCaptainRoundState = {
  active_round: PlatformTournamentDeadlockCaptainRound | null;
  latest_round: PlatformTournamentDeadlockCaptainRound | null;
};

export type PlatformTournamentDeadlockAutoAssignmentPlayer = {
  user_id: string;
  username: string | null;
  rank: string;
  subrank: number;
  playtime: string | null;
  strength: number;
  pool: string[];
  roles: string[];
};

export type PlatformTournamentDeadlockAutoAssignmentCaptain =
  PlatformTournamentDeadlockAutoAssignmentPlayer & {
    assigned_role: string;
  };

export type PlatformTournamentDeadlockAutoAssignmentSlot = {
  slot_number: number;
  allowed_roles: string[];
  desired_heroes: string[];
  assigned_player: PlatformTournamentDeadlockAutoAssignmentPlayer;
  assigned_role: string;
  matched_desired_heroes: string[];
  desired_match_count: number;
  role_match: boolean;
};

export type PlatformTournamentDeadlockAutoAssignmentTeam = {
  team_id: string;
  starter_strength: number;
  starter_average_strength: number;
  captain: PlatformTournamentDeadlockAutoAssignmentCaptain;
  starter_slots: PlatformTournamentDeadlockAutoAssignmentSlot[];
  reserve_slot: PlatformTournamentDeadlockAutoAssignmentSlot | null;
};

export type PlatformTournamentDeadlockAutoAssignmentOptimizationSummary = {
  threshold: number;
  spread_percent: number;
  mad_percent: number;
  std_percent: number;
  candidate_pool_size: number;
  selected_player_count: number;
  source: string;
  pool_step: number | null;
  role_rescue_used: boolean;
  accepted_swap_moves: number;
  accepted_replacement_moves: number;
  accepted_hierarchy_moves: number;
  stage: number | null;
};

export type PlatformTournamentDeadlockAutoAssignmentPreferenceMetrics = {
  starter_slots_total: number;
  starter_preference_slots_total: number;
  starter_role_restricted_slots_total: number;
  starter_role_match_count: number;
  starter_role_match_rate_percent: number;
  starter_desired_slots_total: number;
  starter_desired_slots_with_any_match: number;
  starter_desired_slot_hit_rate_percent: number;
  starter_desired_heroes_requested_total: number;
  starter_desired_heroes_hit_total: number;
  starter_desired_hero_hit_rate_percent: number;
  starter_preference_slots_fully_honored: number;
  starter_preference_slots_fully_honored_rate_percent: number;
  reserve_slots_total: number;
  reserve_desired_slots_total: number;
  reserve_desired_slots_with_any_match: number;
};

export type PlatformTournamentDeadlockAutoAssignmentRun = {
  id: string;
  tournament_id: string;
  source_captain_round_id: number;
  source_ready_round_id: number;
  created_by_user_id: string | null;
  status: string;
  published_at: string | null;
  published_by_user_id: string | null;
  locked_at: string | null;
  locked_by_user_id: string | null;
  summary_text: string;
  teams: PlatformTournamentDeadlockAutoAssignmentTeam[];
  optimization_summary: PlatformTournamentDeadlockAutoAssignmentOptimizationSummary;
  preference_metrics: PlatformTournamentDeadlockAutoAssignmentPreferenceMetrics;
  candidate_pool_user_ids: string[];
  leftover_user_ids: string[];
  is_stale: boolean;
  stale_reasons: string[];
  created_at: string;
};

export type PlatformTournamentDeadlockAutoAssignmentState = {
  latest_run: PlatformTournamentDeadlockAutoAssignmentRun | null;
  published_run: PlatformTournamentDeadlockAutoAssignmentRun | null;
};

export type PlatformTournamentDeadlockAutoAssignmentJob = {
  task_id: string;
  status: string;
};

export type PlatformDeadlockDreamSlot = {
  user_id: string;
  slot_number: number;
  allowed_roles: string[];
  desired_heroes: string[];
  updated_at: string | null;
};

export type PlatformTournamentScopedProfile = {
  profile: Omit<PlatformProfile, "account_email" | "contact_email">;
  deadlock_profile: PlatformDeadlockProfile | null;
  gameplay_frozen?: boolean;
};

export type PlatformTournamentInvite = {
  id: string;
  tournament_id: string;
  code: string;
  note: string | null;
  max_uses: number;
  use_count: number;
  remaining_uses: number;
  expires_at: string | null;
  revoked_at: string | null;
  last_claimed_by_user_id: string | null;
  last_claimed_at: string | null;
  created_at: string;
  is_active: boolean;
};

export type PlatformTournamentMatch = {
  id: string;
  tournament_id: string;
  title: string | null;
  round_number: number;
  sequence_number: number;
  home_label: string;
  away_label: string;
  scheduled_at: string | null;
  status: string;
  home_score: number | null;
  away_score: number | null;
  winner_side: string | null;
  report_note: string | null;
  reported_by_user_id: string | null;
  reported_at: string | null;
  created_at: string;
  available_next_statuses: string[];
};
