/* eslint @typescript-eslint/no-require-imports: "off" -- Playwright loads this reporter as CommonJS. */
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");

const PUBLIC_REQUIRED = [
  "candidate:artifact-identity",
  "candidate:anonymous-public-routes",
  "candidate:public-content-rendering",
];
const PUBLIC_PROJECTS = ["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"];
const REQUIRED = [
  ...PUBLIC_PROJECTS.flatMap((project) => PUBLIC_REQUIRED.map((journey) => `${journey}@${project}`)),
  "candidate:user-workflow@desktop-chromium",
];
const TEST_OUTCOMES = new Set(["expected", "unexpected", "flaky", "skipped"]);
const AUTH_DIAGNOSTIC_PREFIX = "[candidate-auth-diagnostic] ";
const AUTH_DIAGNOSTIC_MAX_BYTES = 768;
const LIFECYCLE_DIAGNOSTIC_PREFIX = "[candidate-lifecycle-diagnostic] ";
const LIFECYCLE_DIAGNOSTIC_MAX_BYTES = 512;
const LIFECYCLE_DIAGNOSTIC_LIMIT = 15;
const LIFECYCLE_PHASES = new Set(["session_context_init", "user_workflow_cleanup"]);
const RSC_DRAIN_DIAGNOSTIC_PREFIX = "[candidate-rsc-drain-diagnostic] ";
const RSC_DRAIN_DIAGNOSTIC_MAX_BYTES = 1024;
const RSC_DRAIN_DIAGNOSTIC_LIMIT = 2;
const RSC_DRAIN_DIAGNOSTIC_KEYS = new Set([
  "project",
  "browser",
  "journey",
  "checkpoint",
  "phase",
  "abort_kind",
  "timeout_ms",
  "elapsed_ms",
  "initial_pending_count",
  "current_pending_count",
  "observed_request_count",
  "response_headers_received_count",
  "body_pending_count",
  "prefetch_hint_count",
  "terminal_event_count",
  "request_failure_count",
  "policy_failure_count",
  "policy_failures_truncated",
  "ledger_overflow",
  "stable_empty_frames",
]);
const RSC_DRAIN_CHECKPOINTS = new Set([
  "tournament_list_navigation",
  "tournament_detail_navigation",
  "home_reset_navigation",
  "tournament_hard_reload",
  "public_content_detail_navigation",
]);
const RSC_DRAIN_PHASES = new Set(["readiness_frames", "request_ledger", "browser_frames"]);
const RSC_DRAIN_ABORT_KINDS = new Set([
  "request_failure",
  "policy_failure",
  "ledger_overflow",
  "context_closed",
  "timeout",
  "frame_error",
]);
const RSC_DRAIN_JOURNEYS = new Set([
  "candidate:anonymous-public-routes",
  "candidate:public-content-rendering",
]);
const TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_PREFIX = "[candidate-tournament-list-rsc-failure-diagnostic] ";
const TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_MAX_BYTES = 768;
const TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_LIMIT = 1;
const TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "phase",
  "first_link_start",
  "first_link_failure",
  "first_flight",
  "category",
  "failure_count",
  "captured_drain_failure_count",
  "outside_drain_failure_count",
  "expected_cancellation_count",
  "policy_failure_count",
  "truncated",
]);
const TOURNAMENT_LINK_PHASES = new Set(["focus", "activation", "destination", "unavailable"]);
const TOURNAMENT_FLIGHT_KINDS = new Set(["prefetch_marked", "unmarked_tree", "other_rsc", "unavailable"]);
const TOURNAMENT_LIST_RSC_FAILURE_PHASES = new Set([
  "captured_drain_snapshot",
  "outside_captured_drain",
  "multiple",
  "failure_event_ledger",
]);
const TOURNAMENT_LIST_RSC_FAILURE_CATEGORIES = new Set([
  "unexpected_request_failure",
  "counter_saturated",
]);
const REQUEST_FAILURE_DIAGNOSTIC_PREFIX = "[candidate-request-failure-diagnostic] ";
const REQUEST_FAILURE_DIAGNOSTIC_MAX_BYTES = 3584;
const REQUEST_FAILURE_DIAGNOSTIC_LIMIT = 4;
const REQUEST_FAILURE_FAMILIES = new Set([
  "home_page",
  "auth_api",
  "content_api",
  "tournament_api",
  "profile_api",
  "other_api",
  "external_origin",
  "next_static",
  "next_runtime",
  "next_rsc",
  "public_asset",
  "document",
  "local_other",
]);
const REQUEST_FAILURE_RESOURCE_TYPES = new Set([
  "document",
  "stylesheet",
  "image",
  "font",
  "script",
  "fetch",
  "xhr",
  "media",
  "other",
]);
const REQUEST_FAILURE_KINDS = new Set([
  "aborted",
  "blocked_csp",
  "blocked_response_policy",
  "blocked_client",
  "dns",
  "timeout",
  "connection",
  "network",
  "other",
  "unknown",
]);
const REQUEST_FAILURE_OWNERSHIPS = new Set([
  "captured_active",
  "captured_closed",
  "started_during_navigation",
  "started_during_page_close",
  "outside_action",
  "navigation",
  "untracked",
]);
const REQUEST_FAILURE_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "failure_count",
  "failures",
  "truncated",
]);
const REQUEST_FAILURE_ENTRY_KEYS = new Set([
  "family",
  "resource_type",
  "is_navigation",
  "failure",
  "count",
  "ownership",
  "method",
  "departure_checkpoint",
  "departure_action",
  "departure_result",
  "page_relation",
  "frame_relation",
  "target_relation",
]);
const REQUEST_FAILURE_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "other"]);
const REQUEST_FAILURE_DEPARTURE_ACTIONS = new Set(["navigation", "page_close", "not_applicable", "unavailable"]);
const REQUEST_FAILURE_DEPARTURE_RESULTS = new Set(["completed", "failed", "active", "not_applicable", "unavailable"]);
const REQUEST_FAILURE_PAGE_RELATIONS = new Set(["same_page", "other_page", "unavailable"]);
const REQUEST_FAILURE_FRAME_RELATIONS = new Set(["main_frame", "subframe", "unavailable"]);
const REQUEST_FAILURE_TARGET_RELATIONS = new Set([
  "source_family_match",
  "target_family_match",
  "source_and_target_family_match",
  "other_family",
  "unknown",
  "not_applicable",
]);
const PROFILE_SELECTION_DIAGNOSTIC_PREFIX = "[candidate-profile-selection-diagnostic] ";
const PROFILE_SELECTION_DIAGNOSTIC_MAX_BYTES = 512;
const PROFILE_SELECTION_DIAGNOSTIC_LIMIT = 1;
const PROFILE_SELECTION_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "pool_count",
  "pool_membership",
  "locator_counts",
  "selected_flags",
  "selected_badge_count",
]);
const API_STATUS_DIAGNOSTIC_PREFIX = "[candidate-api-status-diagnostic] ";
const API_STATUS_DIAGNOSTIC_MAX_BYTES = 512;
const API_STATUS_DIAGNOSTIC_LIMIT = 1;
const API_STATUS_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "operation",
  "expected_status",
  "actual_status",
]);
const API_STATUS_OPERATIONS = new Set([
  "tournament_create",
  "registration_open",
  "invite_create",
  "organizer_join",
  "invite_claim",
  "helper_join",
  "registration_close",
  "ready_check_start",
  "ready_check_vote",
  "ready_check_close",
  "captain_round_start",
  "auto_assignment_enqueue",
  "auto_assignment_poll",
  "auto_assignment_publish",
  "auto_assignment_lock",
  "bracket_summary",
  "match_report",
  "match_schedule",
  "final_tournament_read",
  "final_bracket_read",
]);
const LIFECYCLE_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "phase",
  "primary_failure_present",
  "logout_failure_count",
  "policy_failure_count",
  "close_failure_count",
]);
const HTTP_STATUS_BUCKETS = new Set(["1xx", "2xx", "3xx", "4xx", "5xx", "other"]);
const IMAGE_DIAGNOSTIC_PREFIX = "[candidate-image-diagnostic] ";
const IMAGE_DIAGNOSTIC_MAX_BYTES = 1024;
const PAGE_IMAGE_STATE_DIAGNOSTIC_PREFIX = "[candidate-page-image-state-diagnostic] ";
const PAGE_IMAGE_STATE_DIAGNOSTIC_MAX_BYTES = 2048;
const PAGE_IMAGE_STATE_DIAGNOSTIC_LIMIT = 9;
const PAGE_IMAGE_STATE_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "failure_count",
  "truncated",
  "image_states",
]);
const PAGE_IMAGE_STATE_ENTRY_KEYS = new Set([
  "source_class",
  "document_relation",
  "current_selection",
  "decode_state",
  "ownership",
  "count",
]);
const PAGE_IMAGE_STATE_CHECKPOINTS = new Set([
  "home_mobile_navigation",
  "home_desktop_navigation",
  "tournament_list_navigation",
  "tournament_detail_navigation",
  "bracket_navigation",
  "home_reset_navigation",
  "tournament_link_click",
  "tournament_hard_reload",
  "admin_navigation",
]);
const PAGE_IMAGE_SOURCE_CLASSES = new Set([
  "hero_asset",
  "rank_asset",
  "other_public_asset",
  "other_local",
  "external",
  "invalid",
]);
const PAGE_IMAGE_DOCUMENT_RELATIONS = new Set([
  "old_document",
  "destination_document",
  "same_url_ambiguous",
  "unknown",
]);
const PAGE_IMAGE_CURRENT_SELECTIONS = new Set(["current_src", "not_current_src", "unavailable"]);
const PAGE_IMAGE_DECODE_STATES = new Set([
  "decoded",
  "zero_dimensions",
  "incomplete",
  "not_selected",
  "unavailable",
]);
const IMAGE_DIAGNOSTIC_FAILURES = new Set([
  "none",
  "not_requested",
  "blocked_csp",
  "blocked_cross_origin_policy",
  "blocked_client",
  "network",
  "decode",
  "other",
  "unknown",
  "unavailable",
]);
const IMAGE_DIAGNOSTIC_MIMES = new Set(["image_png", "other_image", "other", "missing", "unavailable"]);
const IMAGE_DIAGNOSTIC_TOP_KEYS = new Set(["project", "checkpoint", "probes", "dom", "csp"]);
const IMAGE_DIAGNOSTIC_PROBE_KEYS = new Set([
  "index",
  "request_count",
  "route_hit_count",
  "fulfilled",
  "status",
  "mime",
  "failure",
  "csp_allowed",
  "source_match",
]);
const IMAGE_DIAGNOSTIC_DOM_KEYS = new Set([
  "availability",
  "image_count",
  "fallback_count",
  "loaded_count",
  "dimensions_count",
  "global_image_count",
  "global_fallback_count",
]);
const IMAGE_DIAGNOSTIC_CSP_KEYS = new Set(["img_src_matches_expected", "img_src_violation_count"]);
const CSP_PROBE_DIAGNOSTIC_PREFIX = "[candidate-csp-probe-diagnostic] ";
const CSP_PROBE_DIAGNOSTIC_MAX_BYTES = 1536;
const CSP_PROBE_DIAGNOSTIC_LIMIT = 1;
const CSP_PROBE_DIAGNOSTIC_TOP_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "document_csp_present",
  "document_csp_policy",
  "before_count",
  "after_count",
  "delta_count",
  "event_count",
  "events_truncated",
  "events",
  "inline_executed",
  "nonce_control_executed",
  "image_route_hit_count",
  "image_route_abort_count",
  "fetch_route_hit_count",
  "fetch_route_abort_count",
]);
const CSP_PROBE_DIAGNOSTIC_EVENT_KEYS = new Set(["directive", "disposition", "blocked_uri"]);
const CSP_PROBE_CHECKPOINTS = new Set(["document_header", "negative_probes"]);
const DOCUMENT_CSP_POLICIES = new Set(["expected", "missing", "mismatch", "unavailable"]);
const CSP_PROBE_DIRECTIVES = new Set(["script", "image", "connect", "other"]);
const CSP_PROBE_DISPOSITIONS = new Set(["enforce", "report", "other"]);
const CSP_PROBE_BLOCKED_URIS = new Set(["inline", "probe_image", "probe_fetch", "other"]);
const POLICY_STATE_DIAGNOSTIC_PREFIX = "[candidate-policy-state-diagnostic] ";
const POLICY_STATE_DIAGNOSTIC_MAX_BYTES = 24576;
const POLICY_STATE_DIAGNOSTIC_LIMITS = new Map([
  ["candidate:artifact-identity", new Map(PUBLIC_PROJECTS.map((project) => [project, 1]))],
  ["candidate:anonymous-public-routes", new Map(PUBLIC_PROJECTS.map((project) => [project, 2]))],
  ["candidate:public-content-rendering", new Map(PUBLIC_PROJECTS.map((project) => [project, 1]))],
  ["candidate:user-workflow", new Map([["desktop-chromium", 14]])],
]);
const POLICY_STATE_DIAGNOSTIC_TOP_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "external_origin_count",
  "failed_local_count",
  "page_error_count",
  "console_error_count",
  "csp_violation_count",
  "console_truncated",
  "console_errors",
  "page_errors",
  "page_error_details",
  "page_error_failure",
  "page_truncated",
]);
const POLICY_STATE_CONSOLE_KEYS = new Set(["category", "family", "http_status", "count"]);
const POLICY_STATE_CONSOLE_CATEGORIES = new Set([
  "csp",
  "resource_http",
  "next_rsc_fallback",
  "hydration",
  "network",
  "other",
]);
const POLICY_STATE_PAGE_KEYS = new Set(["error_class", "count"]);
const POLICY_STATE_PAGE_CLASSES = new Set([
  "syntax_error",
  "type_error",
  "reference_error",
  "range_error",
  "error",
  "other",
  "unavailable",
]);
const POLICY_STATE_PAGE_DETAIL_KEYS = new Set([
  "error_name",
  "react_error_code",
  "navigation_checkpoint",
  "route_family",
  "source_family",
  "source_line",
  "source_column",
  "source_asset_sha256",
  "count",
]);
const POLICY_STATE_PAGE_ERROR_FAILURE_KEYS = new Set([
  "name", "message", "stack", "nearby_requests", "nearby_requests_truncated",
]);
const POLICY_STATE_PAGE_ERROR_REQUEST_KEYS = new Set([
  "ordinal",
  "route",
  "age_at_error_ms",
  "page_relation",
  "same_origin",
  "checkpoint",
  "checkpoint_at_error",
  "departure_action",
  "departure_result",
  "action_at_error",
  "departure_result_at_error",
  "method",
  "resource_type",
  "is_navigation",
  "frame_relation",
  "rsc_header_present",
  "prefetch_header_present",
  "segment_prefetch_header_present",
  "state_tree_header_present",
  "pending_at_error",
  "outcome_at_error",
  "outcome",
  "http_status",
  "failure_code",
  "ownership",
]);
const POLICY_STATE_PAGE_ERROR_REQUEST_ROUTES = new Set([
  "home", "tournament_list", "tournament_detail", "bracket", "admin", "patch_detail", "other_local", "unknown",
]);
const POLICY_STATE_PAGE_ERROR_REQUEST_OUTCOMES = new Set(["pending", "finished", "http_error", "request_failed"]);
const POLICY_STATE_PAGE_ERROR_REQUEST_FAILURE_CODES = new Set([
  "none", "aborted", "blocked_csp", "blocked_response_policy", "blocked_client", "dns",
  "timeout", "connection", "network", "other", "unknown", "unavailable",
]);
const POLICY_STATE_PAGE_ERROR_REQUEST_OWNERSHIP = new Set([
  "not_applicable", "unavailable", "captured_active", "captured_closed", "started_during_navigation",
  "started_during_page_close", "outside_action", "navigation", "untracked",
]);
const POLICY_STATE_DIAGNOSTIC_REJECTION_REASONS = new Set([
  "oversize", "envelope", "json", "top_level", "counts", "collections",
  "console_entry", "console_count", "page_entry", "page_count", "page_detail",
  "page_detail_count", "failure_shape", "failure_stack",
  "request_fields", "request_ordinal", "request_route", "request_age",
  "request_relation", "request_origin", "request_checkpoint", "request_departure",
  "request_method", "request_resource_type", "request_navigation", "request_frame",
  "request_headers", "request_outcome", "request_http_status", "request_failure_code",
  "request_ownership", "request_consistency",
]);
const POLICY_STATE_PAGE_ERROR_REQUEST_RESOURCE_TYPES = new Set([
  "document", "stylesheet", "image", "font", "script", "fetch", "xhr", "media", "other",
]);
const POLICY_STATE_PAGE_ERROR_REQUEST_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "other"]);
const POLICY_STATE_PAGE_ERROR_FAILURE_NAMES = new Set([
  "Error", "TypeError", "ReferenceError", "RangeError", "SyntaxError", "URIError", "EvalError", "AggregateError",
  "DOMException", "AbortError", "NetworkError", "SecurityError", "TimeoutError", "WebKitNetworkError",
]);
const POLICY_STATE_PAGE_ERROR_STACK_FRAME = /^\/_next\/static\/(?:(?!\.{1,2}(?:\/|$))[A-Za-z0-9._-]+\/)*(?!\.{1,2}(?:\/|$))[A-Za-z0-9._-]+\.m?js(?::[0-9]{1,8}:[0-9]{1,8})?$/u;
const POLICY_STATE_PAGE_ERROR_NAMES = new Set([
  "error",
  "type_error",
  "reference_error",
  "range_error",
  "syntax_error",
  "uri_error",
  "eval_error",
  "aggregate_error",
  "dom_exception",
  "abort_error",
  "constraint_error",
  "data_clone_error",
  "data_error",
  "encoding_error",
  "hierarchy_request_error",
  "index_size_error",
  "in_use_attribute_error",
  "invalid_access_error",
  "invalid_character_error",
  "invalid_modification_error",
  "invalid_node_type_error",
  "invalid_state_error",
  "namespace_error",
  "network_error",
  "no_modification_allowed_error",
  "not_allowed_error",
  "not_found_error",
  "not_readable_error",
  "not_supported_error",
  "operation_error",
  "quota_exceeded_error",
  "read_only_error",
  "security_error",
  "timeout_error",
  "transaction_inactive_error",
  "type_mismatch_error",
  "unknown_error",
  "url_mismatch_error",
  "version_error",
  "webkit_network_error",
  "wrong_document_error",
  "unhandled_rejection",
  "other",
  "unavailable",
]);
const POLICY_STATE_NAVIGATION_CHECKPOINTS = new Set([
  "home_mobile_navigation",
  "home_desktop_navigation",
  "tournament_list_navigation",
  "tournament_detail_navigation",
  "bracket_navigation",
  "home_reset_navigation",
  "tournament_link_click",
  "tournament_hard_reload",
  "admin_navigation",
]);
const POLICY_STATE_WORKFLOW_CHECKPOINTS = new Set([
  "setup_sessions",
  "setup_contexts",
  "cover_upload",
  "profile_edit",
  "profile_save",
  "tournament_create",
  "registration",
  "registration_ui",
  "ready_check",
  "assignment",
  "player_clock_install",
  "bracket_player_page_create",
  "bracket_player_navigation",
  "bracket_player_shell",
  "bracket_organizer_page_create",
  "bracket_organizer_navigation",
  "bracket_organizer_shell",
  "bracket_summary",
  "bracket_match_lookup",
  "match_schedule",
  "match_schedule_clock",
  "match_schedule_no_refetch_check",
  "bracket_player_reload",
  "bracket_schedule_display",
  "bracket_organizer_reload",
  "bracket_match_card_lookup",
  "bracket_home_score_fill",
  "bracket_away_score_fill",
  "match_report",
  "match_report_ui",
  "final_state",
]);
const REQUEST_FAILURE_DEPARTURE_CHECKPOINTS = new Set([
  "none",
  "unavailable",
  ...POLICY_STATE_NAVIGATION_CHECKPOINTS,
  ...POLICY_STATE_WORKFLOW_CHECKPOINTS,
]);
const POLICY_STATE_PAGE_ROUTE_FAMILIES = new Set([
  "home",
  "tournament_list",
  "tournament_detail",
  "bracket",
  "admin",
  "patch_detail",
  "other_local",
  "external",
  "unknown",
  "not_applicable",
]);
const POLICY_STATE_PAGE_SOURCE_FAMILIES = new Set([
  "next_static",
  "next_runtime",
  "same_origin_other",
  "external",
  "inline",
  "unknown",
]);

function policyStateDiagnosticLimit(journey, project) {
  return POLICY_STATE_DIAGNOSTIC_LIMITS.get(journey)?.get(project) ?? 0;
}
const WORKFLOW_CHECKPOINT_DIAGNOSTIC_PREFIX = "[candidate-workflow-checkpoint-diagnostic] ";
const WORKFLOW_CHECKPOINT_DIAGNOSTIC_MAX_BYTES = 768;
const WORKFLOW_CHECKPOINT_DIAGNOSTIC_LIMIT = 1;
const WORKFLOW_CHECKPOINT_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "api_operation",
  "api_stage",
  "expected_status",
  "actual_status",
  "error_class",
]);
const WORKFLOW_INVITE_DIAGNOSTIC_KEYS = new Set([...WORKFLOW_CHECKPOINT_DIAGNOSTIC_KEYS, "invite_flight"]);
const INVITE_FLIGHT_FAILURES = new Set([
  "headers_timeout",
  "request_failed_before_headers",
  "request_failed_after_headers",
  "http_non_200",
  "finish_non_null",
  "finish_rejected",
  "finish_timeout",
  "cancelled",
]);
const WORKFLOW_CHECKPOINTS = new Set([
  "setup_sessions",
  "setup_contexts",
  "cover_upload",
  "profile_edit",
  "profile_save",
  "tournament_create",
  "registration",
  "registration_ui",
  "ready_check",
  "assignment",
  "bracket_summary",
  "match_schedule",
  "match_report",
  "final_state",
  "bracket_player_page_create",
  "player_clock_install",
  "bracket_player_navigation",
  "bracket_player_shell",
  "bracket_organizer_page_create",
  "bracket_organizer_navigation",
  "bracket_organizer_shell",
  "bracket_match_lookup",
  "match_schedule_clock",
  "match_schedule_no_refetch_check",
  "bracket_player_reload",
  "bracket_schedule_display",
  "bracket_organizer_reload",
  "bracket_match_card_lookup",
  "bracket_score_focus",
  "bracket_home_score_fill",
  "bracket_away_score_fill",
  "bracket_score_ready",
  "match_report_click",
  "match_report_response",
  "match_report_ui",
]);
const WORKFLOW_API_STAGES = new Set(["none", "csrf", "request", "status", "json"]);
const WORKFLOW_ERROR_CLASSES = new Set([
  "timeout",
  "assertion",
  "type_error",
  "reference_error",
  "range_error",
  "error",
  "other",
  "unavailable",
]);
const WORKFLOW_CLEANUP_DIAGNOSTIC_PREFIX = "[candidate-workflow-cleanup-diagnostic] ";
const WORKFLOW_CLEANUP_DIAGNOSTIC_MAX_BYTES = 4096;
const WORKFLOW_CLEANUP_DIAGNOSTIC_LIMIT = 1;
const WORKFLOW_CLEANUP_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "primary_failure_present",
  "logout_failure_count",
  "cleanup_truncated",
  "logout_failures",
]);
const WORKFLOW_CLEANUP_FAILURE_KEYS = new Set([
  "role",
  "stage",
  "expected_status",
  "actual_status",
  "error_class",
]);
const WORKFLOW_CLEANUP_ROLES = new Set(["organizer", "player", "roster"]);
const WORKFLOW_CLEANUP_STAGES = new Set([
  "csrf",
  "logout_request",
  "logout_status",
  "session_check_request",
  "session_check_status",
]);
const WORKFLOW_CLEANUP_ERROR_CLASSES = new Set([
  "timeout",
  "type_error",
  "reference_error",
  "range_error",
  "error",
  "other",
  "unavailable",
]);
const ADMIN_DENIAL_DIAGNOSTIC_PREFIX = "[candidate-admin-denial-diagnostic] ";
const ADMIN_DENIAL_DIAGNOSTIC_MAX_BYTES = 1536;
const ADMIN_DENIAL_DIAGNOSTIC_LIMIT = 1;
const ADMIN_DENIAL_DIAGNOSTIC_KEYS = new Set([
  "project",
  "journey",
  "checkpoint",
  "api_status",
  "browser_status",
  "browser_route_key",
  "browser_resource_type",
  "browser_is_main_frame_get",
  "browser_no_redirect",
  "non_2xx_count",
  "non_2xx_truncated",
  "non_2xx_responses",
  "admin_404_count",
  "console_404_count",
  "console_other_count",
  "console_truncated",
  "failed_local_count",
  "external_origin_count",
  "page_error_count",
  "csp_violation_count",
]);
const ADMIN_DENIAL_RESPONSE_KEYS = new Set([
  "route_key",
  "status",
  "resource_type",
  "is_navigation",
  "same_origin_bundle_target",
  "count",
]);
const ADMIN_DENIAL_ROUTE_KEYS = new Set([
  "admin_page",
  "public_page",
  "api",
  "hero_image_api",
  "rank_image_api",
  "asset",
  "next_static",
  "next_runtime",
  "local_other",
  "external",
  "invalid",
  "unavailable",
]);
const ADMIN_DENIAL_RESPONSE_ROUTE_KEYS = new Set([
  "admin_page",
  "public_page",
  "api",
  "hero_image_api",
  "rank_image_api",
  "asset",
  "next_static",
  "next_runtime",
  "local_other",
  "external",
  "invalid",
]);
const ADMIN_DENIAL_IMAGE_REDIRECT_ROUTE_KEYS = new Set(["hero_image_api", "rank_image_api"]);
const ADMIN_DENIAL_STATUSES = new Set(["unavailable", "invalid"]);
const ADMIN_DENIAL_RESPONSE_STATUSES = new Set(["invalid"]);

function isApprovedSameOriginBundledGameAssetRedirect(input) {
  if (!input || typeof input !== "object") return false;
  const {
    routeKey,
    sourceUrl,
    location,
    rankAssetVersion,
    requestOrigin,
    method,
    resourceType,
    isNavigation,
    status,
    redirectedFrom,
  } = input;
  if (!(routeKey === "hero_image_api" || routeKey === "rank_image_api")
    || typeof sourceUrl !== "string"
    || typeof location !== "string"
    || location.length < 1
    || location.length > 2048
    || /[\u0000-\u0020\\]/u.test(location)
    || typeof requestOrigin !== "string"
    || method !== "GET"
    || resourceType !== "image"
    || isNavigation !== false
    || status !== 307
    || redirectedFrom !== false) return false;
  try {
    if (typeof rankAssetVersion !== "string" || !/^[A-Za-z0-9_-]{1,32}$/u.test(rankAssetVersion)) return false;
    const base = new URL(requestOrigin);
    if (base.origin !== requestOrigin
      || base.username
      || base.password
      || base.pathname !== "/"
      || base.search
      || base.hash) return false;
    const source = new URL(sourceUrl);
    const expectedSourceSearch = routeKey === "rank_image_api" ? `?v=${rankAssetVersion}` : "";
    if (source.origin !== base.origin || source.username || source.password
      || source.search !== expectedSourceSearch || source.hash) return false;
    const expectedSourcePath = routeKey === "hero_image_api"
      ? /^\/api\/v1\/content\/game-assets\/heroes\/[^/]+\.png$/u
      : /^\/api\/v1\/content\/game-assets\/ranks\/[^/]+\.webp$/u;
    if (!expectedSourcePath.test(source.pathname)) return false;
    const target = new URL(location, base);
    if (target.origin !== base.origin
      || target.username
      || target.password
      || target.search
      || target.hash) return false;
    return routeKey === "hero_image_api"
      ? /^\/assets\/heroes\/(?:[A-Za-z0-9_-]+\.png|placeholder\.svg)$/u.test(target.pathname)
      : /^\/assets\/ranks\/[A-Za-z0-9_-]+\.webp$/u.test(target.pathname);
  } catch {
    return false;
  }
}
const RESULT_STATUSES = new Set(["passed", "failed", "timedOut", "interrupted", "skipped"]);
const FAILURE_STATUSES = new Set(["failed", "timedOut", "interrupted"]);
const FAILURE_ERROR_CLASSES = new Set([
  "timeout",
  "assertion",
  "error",
  "test_error",
  "playwright_error",
  "other",
  "unavailable",
]);
const FAILURE_ERROR_CLASS_MAP = new Map([
  ["TimeoutError", "timeout"],
  ["AssertionError", "assertion"],
  ["Error", "error"],
  ["TestError", "test_error"],
  ["PlaywrightError", "playwright_error"],
]);
const FAILURE_REASONS = new Set([
  "cleanup_failure",
  "target_closed",
  "page_closed",
  "browser_closed",
  "worker_exit",
  "json_parse",
  "timeout",
  "no_error_detail",
  "other",
]);
const CANDIDATE_CLEANUP_FAILURE = "Candidate user workflow cleanup failed.";
const AUTH_DIAGNOSTIC_KEYS = new Set([
  "project",
  "session_cookie_present_before_get",
  "session_status",
  "session_status_bucket",
  "explicit_cookie_control_status",
  "explicit_cookie_control_status_bucket",
]);

function testIdentity(test) {
  try {
    const projectName = test.parent?.project?.()?.name ?? "unknown";
    const id = `${test.title}@${projectName}`;
    return REQUIRED.includes(id) ? { id, projectName } : null;
  } catch {
    return null;
  }
}

function statusBucket(status) {
  if (!Number.isSafeInteger(status) || status < 100 || status > 599) return "other";
  return `${Math.floor(status / 100)}xx`;
}

function validStatus(value, unavailable) {
  return (Number.isSafeInteger(value) && value >= 100 && value <= 599)
    || value === unavailable;
}

function exactKeys(value, expected) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const keys = Object.keys(value);
  return keys.length === expected.size && keys.every((key) => expected.has(key));
}

function boundedCount(value, max = 255) {
  return Number.isSafeInteger(value) && value >= 0 && value <= max;
}

function safeDiagnosticValue(value) {
  return String(value);
}

function writeImageDiagnostic(line, identity) {
  if (identity.id !== `candidate:public-content-rendering@${identity.projectName}`
    || !line.startsWith(IMAGE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > IMAGE_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(IMAGE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, IMAGE_DIAGNOSTIC_TOP_KEYS)
    || payload.project !== identity.projectName
    || !PUBLIC_PROJECTS.includes(payload.project)
    || payload.checkpoint !== "objective_icons"
    || !Array.isArray(payload.probes)
    || payload.probes.length !== 2
    || !exactKeys(payload.dom, IMAGE_DIAGNOSTIC_DOM_KEYS)
    || !exactKeys(payload.csp, IMAGE_DIAGNOSTIC_CSP_KEYS)) return false;
  for (const [index, probe] of payload.probes.entries()) {
    if (!exactKeys(probe, IMAGE_DIAGNOSTIC_PROBE_KEYS)
      || probe.index !== index
      || !(probe.request_count === "unavailable" || boundedCount(probe.request_count))
      || !(probe.route_hit_count === "unavailable" || boundedCount(probe.route_hit_count))
      || typeof probe.fulfilled !== "boolean"
      || (probe.fulfilled && (probe.route_hit_count === "unavailable" || probe.route_hit_count === 0))
      || !(probe.status === "unavailable" || probe.status === "invalid"
        || (Number.isSafeInteger(probe.status) && probe.status >= 100 && probe.status <= 599))
      || !IMAGE_DIAGNOSTIC_MIMES.has(probe.mime)
      || !IMAGE_DIAGNOSTIC_FAILURES.has(probe.failure)
      || !(typeof probe.csp_allowed === "boolean" || probe.csp_allowed === "unavailable")
      || !(typeof probe.source_match === "boolean" || probe.source_match === "unavailable")) return false;
    if (probe.request_count === "unavailable") {
      if (probe.route_hit_count !== "unavailable" || probe.fulfilled
        || probe.status !== "unavailable" || probe.mime !== "unavailable"
        || probe.failure !== "unavailable" || probe.csp_allowed !== "unavailable"
        || probe.source_match !== "unavailable") return false;
    } else if (probe.route_hit_count === "unavailable" || probe.route_hit_count > probe.request_count
      || (probe.request_count === 0 && probe.failure !== "not_requested")
      || (probe.request_count > 0 && probe.failure === "not_requested")) return false;
  }
  const availability = payload.dom.availability;
  if (!["available", "page_closed", "unavailable"].includes(availability)) return false;
  const domCounts = [
    payload.dom.image_count,
    payload.dom.fallback_count,
    payload.dom.loaded_count,
    payload.dom.dimensions_count,
    payload.dom.global_image_count,
    payload.dom.global_fallback_count,
  ];
  if (availability === "available") {
    if (!domCounts.every((value) => boundedCount(value))
      || payload.dom.loaded_count > payload.dom.image_count
      || payload.dom.dimensions_count > payload.dom.image_count) return false;
  } else if (!domCounts.every((value) => value === "unavailable")) return false;
  if (!(typeof payload.csp.img_src_matches_expected === "boolean"
    || payload.csp.img_src_matches_expected === "unavailable")
    || !(payload.csp.img_src_violation_count === "unavailable"
      || boundedCount(payload.csp.img_src_violation_count, 255))) return false;

  const probes = payload.probes.map((probe, index) => (
    `probe${index}_requests=${probe.request_count}`
    + ` probe${index}_route_hits=${probe.route_hit_count}`
    + ` probe${index}_fulfilled=${probe.fulfilled}`
    + ` probe${index}_status=${safeDiagnosticValue(probe.status)}`
    + ` probe${index}_mime=${probe.mime}`
    + ` probe${index}_failure=${probe.failure}`
    + ` probe${index}_csp_allowed=${safeDiagnosticValue(probe.csp_allowed)}`
    + ` probe${index}_source_match=${safeDiagnosticValue(probe.source_match)}`
  )).join(" ");
  const dom = availability === "available"
    ? `probe_image_count=${payload.dom.image_count} probe_fallback_count=${payload.dom.fallback_count}`
      + ` probe_loaded_count=${payload.dom.loaded_count} probe_dimensions_count=${payload.dom.dimensions_count}`
      + ` global_image_count=${payload.dom.global_image_count} global_fallback_count=${payload.dom.global_fallback_count}`
    : `probe_image_count=unavailable probe_fallback_count=unavailable probe_loaded_count=unavailable`
      + ` probe_dimensions_count=unavailable global_image_count=unavailable global_fallback_count=unavailable`;
  process.stdout.write(
    `[candidate-image-diagnostic-safe] journey=${identity.id}`
    + ` project=${identity.projectName} checkpoint=objective_icons ${probes} ${dom}`
    + ` img_src_matches_expected=${safeDiagnosticValue(payload.csp.img_src_matches_expected)}`
    + ` img_src_violation_count=${safeDiagnosticValue(payload.csp.img_src_violation_count)}\n`,
  );
  return true;
}

function safePageImageStateDiagnostic(line, identity) {
  if (identity.id !== `candidate:anonymous-public-routes@${identity.projectName}`
    || !PUBLIC_PROJECTS.includes(identity.projectName)
    || !line.startsWith(PAGE_IMAGE_STATE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > PAGE_IMAGE_STATE_DIAGNOSTIC_MAX_BYTES) return null;
  let payload;
  try {
    payload = JSON.parse(line.slice(PAGE_IMAGE_STATE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return null;
  }
  if (!exactKeys(payload, PAGE_IMAGE_STATE_DIAGNOSTIC_KEYS)
    || payload.project !== identity.projectName
    || payload.journey !== "candidate:anonymous-public-routes"
    || identity.id !== `${payload.journey}@${payload.project}`
    || !PAGE_IMAGE_STATE_CHECKPOINTS.has(payload.checkpoint)
    || !boundedCount(payload.failure_count, 255)
    || payload.failure_count < 1
    || typeof payload.truncated !== "boolean"
    || !Array.isArray(payload.image_states)
    || payload.image_states.length > 8) return null;

  let groupedFailureCount = 0;
  const seenGroups = new Set();
  for (const state of payload.image_states) {
    if (!exactKeys(state, PAGE_IMAGE_STATE_ENTRY_KEYS)
      || !PAGE_IMAGE_SOURCE_CLASSES.has(state.source_class)
      || !PAGE_IMAGE_DOCUMENT_RELATIONS.has(state.document_relation)
      || !PAGE_IMAGE_CURRENT_SELECTIONS.has(state.current_selection)
      || !PAGE_IMAGE_DECODE_STATES.has(state.decode_state)
      || !REQUEST_FAILURE_OWNERSHIPS.has(state.ownership)
      || !boundedCount(state.count, 255)
      || state.count < 1) return null;
    const group = [
      state.source_class,
      state.document_relation,
      state.current_selection,
      state.decode_state,
      state.ownership,
    ].join(":");
    if (seenGroups.has(group)) return null;
    seenGroups.add(group);
    groupedFailureCount += state.count;
  }
  if (payload.truncated
    ? groupedFailureCount > payload.failure_count
    : groupedFailureCount !== payload.failure_count) return null;

  const imageStates = payload.image_states.map((state) => (
    `${state.source_class}:${state.document_relation}:${state.current_selection}`
    + `:${state.decode_state}:${state.ownership}:${state.count}`
  )).join(",") || "none";
  return `[candidate-page-image-state-diagnostic-safe] journey=${identity.id}`
    + ` project=${identity.projectName} checkpoint=${payload.checkpoint}`
    + ` failure_count=${payload.failure_count} truncated=${payload.truncated}`
    + ` image_states=${imageStates}\n`;
}

function safeCspProbeDiagnostic(line, identity) {
  if (identity.id !== `candidate:public-content-rendering@${identity.projectName}`
    || !line.startsWith(CSP_PROBE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > CSP_PROBE_DIAGNOSTIC_MAX_BYTES) return null;
  let payload;
  try {
    payload = JSON.parse(line.slice(CSP_PROBE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return null;
  }
  if (!exactKeys(payload, CSP_PROBE_DIAGNOSTIC_TOP_KEYS)
    || payload.project !== identity.projectName
    || !PUBLIC_PROJECTS.includes(payload.project)
    || payload.journey !== "candidate:public-content-rendering"
    || identity.id !== `${payload.journey}@${payload.project}`
    || !CSP_PROBE_CHECKPOINTS.has(payload.checkpoint)
    || typeof payload.document_csp_present !== "boolean"
    || !DOCUMENT_CSP_POLICIES.has(payload.document_csp_policy)
    || (["expected", "mismatch"].includes(payload.document_csp_policy) && !payload.document_csp_present)
    || (payload.document_csp_policy === "missing" && payload.document_csp_present)
    || !boundedCount(payload.before_count, 255)
    || !boundedCount(payload.after_count, 255)
    || payload.after_count < payload.before_count
    || !boundedCount(payload.delta_count, 255)
    || payload.delta_count !== payload.after_count - payload.before_count
    || !boundedCount(payload.event_count, 255)
    || payload.event_count !== payload.delta_count
    || typeof payload.events_truncated !== "boolean"
    || payload.events_truncated !== (payload.event_count > 8)
    || !Array.isArray(payload.events)
    || payload.events.length !== Math.min(payload.event_count, 8)
    || !(typeof payload.inline_executed === "boolean" || payload.inline_executed === "unavailable")
    || !(typeof payload.nonce_control_executed === "boolean" || payload.nonce_control_executed === "unavailable")
    || !boundedCount(payload.image_route_hit_count, 255)
    || !boundedCount(payload.image_route_abort_count, 255)
    || payload.image_route_abort_count > payload.image_route_hit_count
    || !boundedCount(payload.fetch_route_hit_count, 255)
    || !boundedCount(payload.fetch_route_abort_count, 255)
    || payload.fetch_route_abort_count > payload.fetch_route_hit_count) return null;
  if (payload.checkpoint === "document_header"
    && (payload.after_count !== payload.before_count
      || payload.delta_count !== 0
      || payload.event_count !== 0
      || payload.events_truncated
      || payload.events.length !== 0
      || payload.inline_executed !== "unavailable"
      || payload.nonce_control_executed !== "unavailable")) return null;
  for (const event of payload.events) {
    if (!exactKeys(event, CSP_PROBE_DIAGNOSTIC_EVENT_KEYS)
      || !CSP_PROBE_DIRECTIVES.has(event.directive)
      || !CSP_PROBE_DISPOSITIONS.has(event.disposition)
      || !CSP_PROBE_BLOCKED_URIS.has(event.blocked_uri)) return null;
  }
  const events = payload.events.map((event) => `${event.directive}:${event.disposition}:${event.blocked_uri}`).join(",")
    || "none";
  return `[candidate-csp-probe-diagnostic-safe] journey=${identity.id}`
    + ` project=${identity.projectName} checkpoint=${payload.checkpoint}`
    + ` document_csp_present=${payload.document_csp_present}`
    + ` document_csp_policy=${payload.document_csp_policy}`
    + ` before_count=${payload.before_count} after_count=${payload.after_count}`
    + ` delta_count=${payload.delta_count} event_count=${payload.event_count}`
    + ` events_truncated=${payload.events_truncated} events=${events}`
    + ` inline_executed=${payload.inline_executed}`
    + ` nonce_control_executed=${payload.nonce_control_executed}`
    + ` image_route_hits=${payload.image_route_hit_count}`
    + ` image_route_aborts=${payload.image_route_abort_count}`
    + ` fetch_route_hits=${payload.fetch_route_hit_count}`
    + ` fetch_route_aborts=${payload.fetch_route_abort_count}\n`;
}

function safePolicyStatePageErrorMessage(raw) {
  return raw
    .replace(/[\u0000-\u001f\u007f]/gu, " ")
    .replace(/https?:\/\/[^\s)]+/giu, "[url]")
    .replace(/\b(?:localhost|(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+|(?:\d{1,3}\.){3}\d{1,3})(?::\d{1,5})?\/[^\s)]*/giu, "[url]")
    .replace(/\/[^\s)]*\?[^\s)]*/gu, "[url]")
    .replace(/\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/giu, "[email]")
    .replace(/\b(Bearer|Basic)\s+[^\s,;]+/giu, "$1 [redacted]")
    .replace(/\b(authorization|proxy-authorization|cookie|set-cookie|token|password|credential|secret|session|csrf|api[_-]?key)\b\s*[:=]\s*[^,;\s]+/giu, "$1=[redacted]")
    .replace(/\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*\b/gu, "[jwt]")
    .replace(/\b[A-Fa-f0-9]{32,}\b/gu, "[opaque]")
    .replace(/\b[A-Za-z0-9_-]{48,}\b/gu, "[opaque]")
    .replace(/\s+/gu, " ")
    .trim()
    .slice(0, 512);
}

function policyStatePageErrorRequestRejectionReason(request) {
  if (!exactKeys(request, POLICY_STATE_PAGE_ERROR_REQUEST_KEYS)) return "request_fields";
  if (!Number.isSafeInteger(request.ordinal) || request.ordinal < 1 || request.ordinal > 16) return "request_ordinal";
  if (!POLICY_STATE_PAGE_ERROR_REQUEST_ROUTES.has(request.route)) return "request_route";
  if (!(request.age_at_error_ms === "over_30m"
    || (Number.isSafeInteger(request.age_at_error_ms) && request.age_at_error_ms >= 0 && request.age_at_error_ms <= 1_800_000))) return "request_age";
  if (!["same_page", "other_page", "unavailable"].includes(request.page_relation)) return "request_relation";
  if (request.same_origin !== true) return "request_origin";
  if (!(request.checkpoint === "none" || POLICY_STATE_NAVIGATION_CHECKPOINTS.has(request.checkpoint))
    || !(request.checkpoint_at_error === "none" || POLICY_STATE_NAVIGATION_CHECKPOINTS.has(request.checkpoint_at_error))) return "request_checkpoint";
  if (!["none", "navigation", "page_close"].includes(request.departure_action)
    || !["none", "active", "completed", "failed", "unavailable"].includes(request.departure_result)
    || !["none", "navigation", "page_close"].includes(request.action_at_error)
    || !["none", "active", "completed", "failed", "unavailable"].includes(request.departure_result_at_error)) return "request_departure";
  if (!POLICY_STATE_PAGE_ERROR_REQUEST_METHODS.has(request.method)) return "request_method";
  if (!POLICY_STATE_PAGE_ERROR_REQUEST_RESOURCE_TYPES.has(request.resource_type)) return "request_resource_type";
  if (typeof request.is_navigation !== "boolean") return "request_navigation";
  if (!["main_frame", "subframe", "unavailable"].includes(request.frame_relation)) return "request_frame";
  if (typeof request.rsc_header_present !== "boolean"
    || typeof request.prefetch_header_present !== "boolean"
    || typeof request.segment_prefetch_header_present !== "boolean"
    || typeof request.state_tree_header_present !== "boolean") return "request_headers";
  if (typeof request.pending_at_error !== "boolean"
    || !POLICY_STATE_PAGE_ERROR_REQUEST_OUTCOMES.has(request.outcome_at_error)
    || !POLICY_STATE_PAGE_ERROR_REQUEST_OUTCOMES.has(request.outcome)) return "request_outcome";
  if (!(request.http_status === "unavailable")
    && !(Number.isSafeInteger(request.http_status) && request.http_status >= 100 && request.http_status <= 599)) return "request_http_status";
  if (!POLICY_STATE_PAGE_ERROR_REQUEST_FAILURE_CODES.has(request.failure_code)) return "request_failure_code";
  if (!POLICY_STATE_PAGE_ERROR_REQUEST_OWNERSHIP.has(request.ownership)) return "request_ownership";
  if (request.pending_at_error !== (request.outcome_at_error === "pending")
    || (request.outcome === "request_failed"
      && (request.failure_code === "none" || request.failure_code === "unavailable" || request.ownership === "not_applicable" || request.ownership === "unavailable"))
    || (request.outcome !== "request_failed" && request.failure_code !== "none")) return "request_consistency";
  return null;
}

function formatPolicyStatePageErrorRequests(requests) {
  return requests.map((request) => [
    request.ordinal,
    request.route,
    `age_ms=${request.age_at_error_ms}`,
    `page=${request.page_relation}`,
    `checkpoint=${request.checkpoint}>${request.checkpoint_at_error}`,
    `action=${request.departure_action}>${request.action_at_error}`,
    `result=${request.departure_result}>${request.departure_result_at_error}`,
    `${request.method}:${request.resource_type}`,
    `nav=${request.is_navigation}`,
    `frame=${request.frame_relation}`,
    `rsc=${request.rsc_header_present}`,
    `prefetch=${request.prefetch_header_present}`,
    `segment=${request.segment_prefetch_header_present}`,
    `state=${request.state_tree_header_present}`,
    `pending_at_error=${request.pending_at_error}`,
    `outcome_at_error=${request.outcome_at_error}`,
    `outcome=${request.outcome}`,
    `http=${request.http_status}`,
    `failure=${request.failure_code}`,
    `ownership=${request.ownership}`,
  ].join(":")).join("|") || "none";
}

function safePolicyStateFailureAttribution(payload) {
  const result = {
    page_error_class: "unavailable",
    error_name: "unavailable",
    step: "unavailable",
  };
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return result;

  const pageErrors = payload.page_errors;
  if (Array.isArray(pageErrors) && pageErrors.length === 1) {
    const [pageError] = pageErrors;
    if (exactKeys(pageError, POLICY_STATE_PAGE_KEYS)
      && POLICY_STATE_PAGE_CLASSES.has(pageError.error_class)
      && boundedCount(pageError.count, 255)
      && pageError.count > 0) {
      result.page_error_class = pageError.error_class;
    }
  }

  const failureName = payload.page_error_failure?.name;
  if (typeof failureName === "string"
    && Buffer.byteLength(failureName, "utf8") <= 128
    && POLICY_STATE_PAGE_ERROR_FAILURE_NAMES.has(failureName)) {
    result.error_name = failureName;
  }

  const details = payload.page_error_details;
  if (Array.isArray(details) && details.length === 1) {
    const [detail] = details;
    if (exactKeys(detail, POLICY_STATE_PAGE_DETAIL_KEYS)
      && POLICY_STATE_PAGE_ERROR_NAMES.has(detail.error_name)
      && (detail.react_error_code === "none"
        || (Number.isSafeInteger(detail.react_error_code) && detail.react_error_code >= 1 && detail.react_error_code <= 9999))
      && (detail.navigation_checkpoint === "none"
        || POLICY_STATE_NAVIGATION_CHECKPOINTS.has(detail.navigation_checkpoint))
      && POLICY_STATE_PAGE_ROUTE_FAMILIES.has(detail.route_family)
      && (detail.navigation_checkpoint === "none"
        ? detail.route_family !== "not_applicable"
        : detail.route_family === "not_applicable")
      && boundedCount(detail.count, 255)
      && detail.count > 0) {
      result.step = detail.navigation_checkpoint;
    }
  }
  return result;
}

function safePolicyStateDiagnostic(line, identity, onRejected = () => {}) {
  const reject = (reason, payload = null) => {
    onRejected(reason, safePolicyStateFailureAttribution(payload));
    return null;
  };
  const identityJourney = identity.id.slice(0, identity.id.lastIndexOf("@"));
  if (!policyStateDiagnosticLimit(identityJourney, identity.projectName)
    || !line.startsWith(POLICY_STATE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > POLICY_STATE_DIAGNOSTIC_MAX_BYTES) return reject("envelope");
  let payload;
  try {
    payload = JSON.parse(line.slice(POLICY_STATE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return reject("json");
  }
  const project = identity.projectName;
  if (!exactKeys(payload, POLICY_STATE_DIAGNOSTIC_TOP_KEYS)
    || payload.project !== project
    || !policyStateDiagnosticLimit(payload.journey, project)
    || identity.id !== `${payload.journey}@${project}`
    || payload.checkpoint !== "assert_policy"
    || typeof payload.console_truncated !== "boolean"
    || typeof payload.page_truncated !== "boolean"
    || !Array.isArray(payload.console_errors)
    || !Array.isArray(payload.page_errors)
    || !Array.isArray(payload.page_error_details)) return reject("top_level", payload);
  if (!boundedCount(payload.external_origin_count, 255)
    || !boundedCount(payload.failed_local_count, 255)
    || !boundedCount(payload.page_error_count, 255)
    || !boundedCount(payload.console_error_count, 255)
    || !boundedCount(payload.csp_violation_count, 255)) return reject("counts", payload);
  if (payload.console_errors.length > 6
    || payload.page_errors.length > 4
    || payload.page_error_details.length > 4) return reject("collections", payload);

  let consoleCount = 0;
  const seenConsoleGroups = new Set();
  for (const error of payload.console_errors) {
    if (!exactKeys(error, POLICY_STATE_CONSOLE_KEYS)
      || !POLICY_STATE_CONSOLE_CATEGORIES.has(error.category)
      || !(REQUEST_FAILURE_FAMILIES.has(error.family) || error.family === "unavailable")
      || !(error.http_status === "unavailable"
        || (Number.isSafeInteger(error.http_status) && error.http_status >= 100 && error.http_status <= 599))
      || !boundedCount(error.count, 255)
      || error.count < 1) return reject("console_entry", payload);
    const group = `${error.category}:${error.family}:${error.http_status}`;
    if (seenConsoleGroups.has(group)) return reject("console_entry", payload);
    seenConsoleGroups.add(group);
    consoleCount += error.count;
  }
  if (payload.console_truncated ? consoleCount > payload.console_error_count : consoleCount !== payload.console_error_count) {
    return reject("console_count", payload);
  }

  let pageCount = 0;
  const seenPageClasses = new Set();
  for (const error of payload.page_errors) {
    if (!exactKeys(error, POLICY_STATE_PAGE_KEYS)
      || !POLICY_STATE_PAGE_CLASSES.has(error.error_class)
      || !boundedCount(error.count, 255)
      || error.count < 1
      || seenPageClasses.has(error.error_class)) return reject("page_entry", payload);
    seenPageClasses.add(error.error_class);
    pageCount += error.count;
  }
  if (payload.page_truncated ? pageCount > payload.page_error_count : pageCount !== payload.page_error_count) {
    return reject("page_count", payload);
  }

  let pageDetailCount = 0;
  const seenPageDetails = new Set();
  for (const detail of payload.page_error_details) {
    if (!exactKeys(detail, POLICY_STATE_PAGE_DETAIL_KEYS)
      || !POLICY_STATE_PAGE_ERROR_NAMES.has(detail.error_name)
      || !(detail.react_error_code === "none"
        || (Number.isSafeInteger(detail.react_error_code) && detail.react_error_code >= 1 && detail.react_error_code <= 9999))
      || !(detail.navigation_checkpoint === "none"
        || POLICY_STATE_NAVIGATION_CHECKPOINTS.has(detail.navigation_checkpoint))
      || !POLICY_STATE_PAGE_ROUTE_FAMILIES.has(detail.route_family)
      || !(detail.navigation_checkpoint === "none"
        ? detail.route_family !== "not_applicable"
        : detail.route_family === "not_applicable")
      || !POLICY_STATE_PAGE_SOURCE_FAMILIES.has(detail.source_family)
      || !(detail.source_line === "unavailable"
        || (Number.isSafeInteger(detail.source_line) && detail.source_line >= 1 && detail.source_line <= 10_000_000))
      || !(detail.source_column === "unavailable"
        || (Number.isSafeInteger(detail.source_column) && detail.source_column >= 1 && detail.source_column <= 10_000_000))
      || !(detail.source_asset_sha256 === "unavailable"
        || (typeof detail.source_asset_sha256 === "string" && /^[0-9a-f]{64}$/u.test(detail.source_asset_sha256)))
      || (detail.source_asset_sha256 !== "unavailable" && detail.source_family !== "next_static")
      || !boundedCount(detail.count, 255)
      || detail.count < 1) return reject("page_detail", payload);
    const group = [
      detail.error_name,
      detail.react_error_code,
      detail.navigation_checkpoint,
      detail.route_family,
      detail.source_family,
      detail.source_line,
      detail.source_column,
      detail.source_asset_sha256,
    ].join(":");
    if (seenPageDetails.has(group)) return reject("page_detail", payload);
    seenPageDetails.add(group);
    pageDetailCount += detail.count;
  }
  if (payload.page_truncated ? pageDetailCount > payload.page_error_count : pageDetailCount !== payload.page_error_count) {
    return reject("page_detail_count", payload);
  }

  let pageErrorFailure = "";
  if (payload.page_error_failure !== null) {
    const failureScope = identity.id === `candidate:anonymous-public-routes@${identity.projectName}`
      && PUBLIC_PROJECTS.includes(identity.projectName)
      && payload.project === identity.projectName
      && payload.journey === "candidate:anonymous-public-routes"
      && payload.page_error_count > 0;
    const failure = payload.page_error_failure;
    if (!failureScope
      || !exactKeys(failure, POLICY_STATE_PAGE_ERROR_FAILURE_KEYS)
      || typeof failure.name !== "string"
      || Buffer.byteLength(failure.name, "utf8") > 128
      || typeof failure.message !== "string"
      || Buffer.byteLength(failure.message, "utf8") > 8192
      || !Array.isArray(failure.stack)
      || failure.stack.length > 4
      || !Array.isArray(failure.nearby_requests)
      || failure.nearby_requests.length > 4
      || typeof failure.nearby_requests_truncated !== "boolean") return reject("failure_shape", payload);
    const invalidRequest = failure.nearby_requests
      .map((request) => policyStatePageErrorRequestRejectionReason(request))
      .find((reason) => reason !== null);
    if (invalidRequest) return reject(invalidRequest, payload);
    if (failure.stack.some((frame) => (
        typeof frame !== "string"
        || Buffer.byteLength(frame, "utf8") > 256
        || !POLICY_STATE_PAGE_ERROR_STACK_FRAME.test(frame)
        || /(?:[A-Fa-f0-9]{32,}|[A-Za-z0-9_-]{48,})/u.test(frame)
      ))) return reject("failure_stack", payload);
    const name = POLICY_STATE_PAGE_ERROR_FAILURE_NAMES.has(failure.name) ? failure.name : "other";
    const message = safePolicyStatePageErrorMessage(failure.message);
    pageErrorFailure = ` page_error_failure_name=${name}`
      + ` page_error_failure_message=${JSON.stringify(message)}`
      + ` page_error_failure_stack=${failure.stack.join(",") || "none"}`
      + ` page_error_request_temporal_only=truncated=${failure.nearby_requests_truncated},`
      + `${formatPolicyStatePageErrorRequests(failure.nearby_requests)}`;
  }

  const consoleErrors = payload.console_errors.map((error) => (
    `${error.category}:${error.family}:${error.http_status}:${error.count}`
  )).join(",") || "none";
  const pageErrors = payload.page_errors.map((error) => `${error.error_class}:${error.count}`).join(",") || "none";
  const pageErrorDetails = payload.page_error_details.map((detail) => (
    `${detail.error_name}:${detail.react_error_code}:${detail.navigation_checkpoint}:${detail.route_family}`
      + `:${detail.source_family}:${detail.source_line}:${detail.source_column}:${detail.source_asset_sha256}:${detail.count}`
  )).join(",") || "none";
  return `[candidate-policy-state-diagnostic-safe] journey=${identity.id}`
    + ` project=${project} checkpoint=assert_policy`
    + ` external_origin_count=${payload.external_origin_count}`
    + ` failed_local_count=${payload.failed_local_count}`
    + ` page_error_count=${payload.page_error_count}`
    + ` console_error_count=${payload.console_error_count}`
    + ` csp_violation_count=${payload.csp_violation_count}`
    + ` console_truncated=${payload.console_truncated} console_errors=${consoleErrors}`
    + ` page_truncated=${payload.page_truncated} page_errors=${pageErrors}`
    + ` page_error_details=${pageErrorDetails}`
    + `${pageErrorFailure}\n`;
}

function rejectedPolicyStateDiagnostic(identity, reason, attribution = null) {
  const rejectionReason = POLICY_STATE_DIAGNOSTIC_REJECTION_REASONS.has(reason)
    ? reason
    : "top_level";
  const safeAttribution = attribution ?? {
    page_error_class: "unavailable",
    error_name: "unavailable",
    step: "unavailable",
  };
  return `[candidate-policy-state-diagnostic-rejected-safe] journey=${identity.id}`
    + ` project=${identity.projectName} reason=${rejectionReason}`
    + ` page_error_class=${safeAttribution.page_error_class}`
    + ` error_name=${safeAttribution.error_name}`
    + ` step=${safeAttribution.step}\n`;
}

function safeWorkflowCheckpointDiagnostic(line, identity) {
  if (identity.id !== "candidate:user-workflow@desktop-chromium"
    || !line.startsWith(WORKFLOW_CHECKPOINT_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > WORKFLOW_CHECKPOINT_DIAGNOSTIC_MAX_BYTES) return null;
  let payload;
  try {
    payload = JSON.parse(line.slice(WORKFLOW_CHECKPOINT_DIAGNOSTIC_PREFIX.length));
  } catch {
    return null;
  }
  const inviteFailure = exactKeys(payload, WORKFLOW_INVITE_DIAGNOSTIC_KEYS)
    && payload.checkpoint === "registration_ui"
    && payload.api_operation === "none"
    && INVITE_FLIGHT_FAILURES.has(payload.invite_flight);
  if ((!inviteFailure && !exactKeys(payload, WORKFLOW_CHECKPOINT_DIAGNOSTIC_KEYS))
    || payload.project !== "desktop-chromium"
    || payload.journey !== "candidate:user-workflow"
    || identity.id !== `${payload.journey}@${payload.project}`
    || !WORKFLOW_CHECKPOINTS.has(payload.checkpoint)
    || !(payload.api_operation === "none" || API_STATUS_OPERATIONS.has(payload.api_operation))
    || !WORKFLOW_API_STAGES.has(payload.api_stage)
    || !(payload.expected_status === "unavailable"
      || (Number.isSafeInteger(payload.expected_status) && payload.expected_status >= 100 && payload.expected_status <= 599))
    || !(payload.actual_status === "unavailable"
      || (Number.isSafeInteger(payload.actual_status) && payload.actual_status >= 100 && payload.actual_status <= 599))
    || !WORKFLOW_ERROR_CLASSES.has(payload.error_class)) return null;
  if ((payload.api_operation === "none") !== (payload.api_stage === "none")
    || (payload.api_operation === "none"
      && (payload.expected_status !== "unavailable" || payload.actual_status !== "unavailable"))
    || (payload.api_operation !== "none"
      && (payload.expected_status === "unavailable"
        || (["csrf", "request"].includes(payload.api_stage) && payload.actual_status !== "unavailable")
        || (["status", "json"].includes(payload.api_stage) && payload.actual_status === "unavailable")))) return null;
  return `[candidate-workflow-checkpoint-safe] journey=${identity.id}`
    + ` project=desktop-chromium checkpoint=${payload.checkpoint}`
    + ` api_operation=${payload.api_operation} api_stage=${payload.api_stage}`
    + ` expected_status=${payload.expected_status} actual_status=${payload.actual_status}`
    + ` error_class=${payload.error_class}`
    + (inviteFailure ? ` invite_flight=${payload.invite_flight}\n` : "\n");
}

function safeWorkflowCleanupDiagnostic(line, identity) {
  if (identity.id !== "candidate:user-workflow@desktop-chromium"
    || !line.startsWith(WORKFLOW_CLEANUP_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > WORKFLOW_CLEANUP_DIAGNOSTIC_MAX_BYTES) return null;
  let payload;
  try {
    payload = JSON.parse(line.slice(WORKFLOW_CLEANUP_DIAGNOSTIC_PREFIX.length));
  } catch {
    return null;
  }
  if (!exactKeys(payload, WORKFLOW_CLEANUP_DIAGNOSTIC_KEYS)
    || payload.project !== "desktop-chromium"
    || payload.journey !== "candidate:user-workflow"
    || payload.checkpoint !== "user_workflow_cleanup"
    || typeof payload.primary_failure_present !== "boolean"
    || !boundedCount(payload.logout_failure_count, 14)
    || payload.logout_failure_count < 1
    || typeof payload.cleanup_truncated !== "boolean"
    || !Array.isArray(payload.logout_failures)
    || payload.logout_failures.length < 1
    || payload.logout_failures.length > 14) return null;

  for (const failure of payload.logout_failures) {
    if (!exactKeys(failure, WORKFLOW_CLEANUP_FAILURE_KEYS)
      || !WORKFLOW_CLEANUP_ROLES.has(failure.role)
      || !WORKFLOW_CLEANUP_STAGES.has(failure.stage)
      || ![failure.expected_status, failure.actual_status].every((status) => (
        status === "unavailable"
        || (Number.isSafeInteger(status) && status >= 100 && status <= 599)
      ))
      || !WORKFLOW_CLEANUP_ERROR_CLASSES.has(failure.error_class)) return null;
  }
  if (payload.cleanup_truncated
    ? payload.logout_failures.length >= payload.logout_failure_count
    : payload.logout_failures.length !== payload.logout_failure_count) return null;

  const failures = payload.logout_failures.map((failure) => (
    `${failure.role}:${failure.stage}:${failure.expected_status}:${failure.actual_status}:${failure.error_class}`
  )).join(",");
  return `[candidate-workflow-cleanup-diagnostic-safe] journey=${identity.id}`
    + ` project=desktop-chromium checkpoint=user_workflow_cleanup`
    + ` primary_failure_present=${payload.primary_failure_present}`
    + ` logout_failure_count=${payload.logout_failure_count}`
    + ` cleanup_truncated=${payload.cleanup_truncated} logout_failures=${failures}\n`;
}

function safeAdminDenialDiagnostic(line, identity) {
  if (!line.startsWith(ADMIN_DENIAL_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > ADMIN_DENIAL_DIAGNOSTIC_MAX_BYTES) return null;
  let payload;
  try {
    payload = JSON.parse(line.slice(ADMIN_DENIAL_DIAGNOSTIC_PREFIX.length));
  } catch {
    return null;
  }
  const project = identity.projectName;
  if (!PUBLIC_PROJECTS.includes(project)
    || identity.id !== `candidate:anonymous-public-routes@${project}`
    || !exactKeys(payload, ADMIN_DENIAL_DIAGNOSTIC_KEYS)
    || payload.project !== project
    || payload.journey !== "candidate:anonymous-public-routes"
    || payload.checkpoint !== "admin_denial_probe"
    || ![payload.api_status, payload.browser_status].every((status) => (
      ADMIN_DENIAL_STATUSES.has(status)
      || (Number.isSafeInteger(status) && status >= 100 && status <= 599)
    ))
    || !ADMIN_DENIAL_ROUTE_KEYS.has(payload.browser_route_key)
    || !(payload.browser_resource_type === "unavailable"
      || REQUEST_FAILURE_RESOURCE_TYPES.has(payload.browser_resource_type))
    || typeof payload.browser_is_main_frame_get !== "boolean"
    || typeof payload.browser_no_redirect !== "boolean"
    || !boundedCount(payload.non_2xx_count, 255)
    || typeof payload.non_2xx_truncated !== "boolean"
    || !Array.isArray(payload.non_2xx_responses)
    || payload.non_2xx_responses.length > 8
    || !boundedCount(payload.admin_404_count, 255)
    || !boundedCount(payload.console_404_count, 255)
    || !boundedCount(payload.console_other_count, 255)
    || typeof payload.console_truncated !== "boolean"
    || !boundedCount(payload.failed_local_count, 255)
    || !boundedCount(payload.external_origin_count, 255)
    || !boundedCount(payload.page_error_count, 255)
    || !(payload.csp_violation_count === "unavailable" || boundedCount(payload.csp_violation_count, 255))) return null;

  let responseCount = 0;
  let admin404Count = 0;
  const seenResponses = new Set();
  for (const response of payload.non_2xx_responses) {
    if (!exactKeys(response, ADMIN_DENIAL_RESPONSE_KEYS)
      || !ADMIN_DENIAL_RESPONSE_ROUTE_KEYS.has(response.route_key)
      || !(ADMIN_DENIAL_RESPONSE_STATUSES.has(response.status)
        || (Number.isSafeInteger(response.status) && response.status >= 100 && response.status <= 599))
      || !REQUEST_FAILURE_RESOURCE_TYPES.has(response.resource_type)
      || typeof response.is_navigation !== "boolean"
      || typeof response.same_origin_bundle_target !== "boolean"
      || (response.same_origin_bundle_target
        && (!ADMIN_DENIAL_IMAGE_REDIRECT_ROUTE_KEYS.has(response.route_key)
          || response.status !== 307
          || response.resource_type !== "image"
          || response.is_navigation))
      || !boundedCount(response.count, 255)
      || response.count < 1) return null;
    const key = `${response.route_key}:${response.status}:${response.resource_type}:${response.is_navigation}:${response.same_origin_bundle_target}`;
    if (seenResponses.has(key)) return null;
    seenResponses.add(key);
    responseCount += response.count;
    if (response.route_key === "admin_page" && response.status === 404) admin404Count += response.count;
  }
  if ((responseCount > payload.non_2xx_count && payload.non_2xx_count !== 255)
    || (admin404Count > payload.admin_404_count && payload.admin_404_count !== 255)
    || (responseCount < payload.non_2xx_count && !payload.non_2xx_truncated)
    || (admin404Count < payload.admin_404_count && !payload.non_2xx_truncated
      && payload.admin_404_count !== 255)
    || payload.admin_404_count > payload.non_2xx_count
    || (!payload.non_2xx_truncated && payload.non_2xx_count < 255
      && responseCount !== payload.non_2xx_count)
    || (!payload.non_2xx_truncated && payload.admin_404_count < 255
      && admin404Count !== payload.admin_404_count)) return null;

  const responses = payload.non_2xx_responses.map((response) => (
    `${response.route_key}:${response.status}:${response.resource_type}`
    + `:${response.is_navigation ? "navigation" : "subresource"}`
    + `:${response.same_origin_bundle_target}:${response.count}`
  )).join(",") || "none";
  return `[candidate-admin-denial-diagnostic-safe] journey=${identity.id}`
    + ` project=${project} checkpoint=admin_denial_probe`
    + ` api_status=${payload.api_status} browser_status=${payload.browser_status}`
    + ` browser_route_key=${payload.browser_route_key}`
    + ` browser_resource_type=${payload.browser_resource_type}`
    + ` browser_is_main_frame_get=${payload.browser_is_main_frame_get}`
    + ` browser_no_redirect=${payload.browser_no_redirect}`
    + ` non_2xx_count=${payload.non_2xx_count}`
    + ` non_2xx_truncated=${payload.non_2xx_truncated} non_2xx_responses=${responses}`
    + ` admin_404_count=${payload.admin_404_count}`
    + ` console_404_count=${payload.console_404_count}`
    + ` console_other_count=${payload.console_other_count}`
    + ` console_truncated=${payload.console_truncated}`
    + ` failed_local_count=${payload.failed_local_count}`
    + ` external_origin_count=${payload.external_origin_count}`
    + ` page_error_count=${payload.page_error_count}`
    + ` csp_violation_count=${payload.csp_violation_count}\n`;
}

function writeAuthDiagnostic(line, identity) {
  if (!line.startsWith(AUTH_DIAGNOSTIC_PREFIX) || Buffer.byteLength(`${line}\n`, "utf8") > AUTH_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(AUTH_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return false;
  const keys = Object.keys(payload);
  if (keys.length !== AUTH_DIAGNOSTIC_KEYS.size || keys.some((key) => !AUTH_DIAGNOSTIC_KEYS.has(key))) return false;
  if (payload.project !== identity.projectName || !PUBLIC_PROJECTS.includes(payload.project)
    || typeof payload.session_cookie_present_before_get !== "boolean"
    || !validStatus(payload.session_status, "invalid")
    || !validStatus(payload.explicit_cookie_control_status, "unavailable")) return false;
  const sessionBucket = statusBucket(payload.session_status);
  const controlBucket = payload.explicit_cookie_control_status === "unavailable"
    ? "unavailable"
    : statusBucket(payload.explicit_cookie_control_status);
  if (!HTTP_STATUS_BUCKETS.has(payload.session_status_bucket)
    || payload.session_status_bucket !== sessionBucket
    || (payload.explicit_cookie_control_status_bucket !== "unavailable"
      && !HTTP_STATUS_BUCKETS.has(payload.explicit_cookie_control_status_bucket))
    || payload.explicit_cookie_control_status_bucket !== controlBucket) return false;
  process.stdout.write(
    `[candidate-auth-diagnostic-safe] journey=${identity.id}`
    + ` project=${identity.projectName}`
    + ` session_cookie_present_before_get=${payload.session_cookie_present_before_get}`
    + ` session_status=${payload.session_status}`
    + ` session_status_bucket=${sessionBucket}`
    + ` explicit_cookie_control_status=${payload.explicit_cookie_control_status}`
    + ` explicit_cookie_control_status_bucket=${controlBucket}\n`,
  );
  return true;
}

function writeLifecycleDiagnostic(line, identity) {
  if (!line.startsWith(LIFECYCLE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > LIFECYCLE_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(LIFECYCLE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, LIFECYCLE_DIAGNOSTIC_KEYS)
    || payload.project !== identity.projectName
    || !PUBLIC_PROJECTS.includes(payload.project)
    || typeof payload.journey !== "string"
    || identity.id !== `${payload.journey}@${identity.projectName}`
    || !LIFECYCLE_PHASES.has(payload.phase)
    || typeof payload.primary_failure_present !== "boolean"
    || !boundedCount(payload.logout_failure_count, 14)
    || !boundedCount(payload.policy_failure_count, 14)
    || !boundedCount(payload.close_failure_count, 14)) return false;
  const failureCount = payload.logout_failure_count + payload.policy_failure_count + payload.close_failure_count;
  if (failureCount === 0
    || (payload.phase === "session_context_init"
      && (payload.logout_failure_count !== 0 || payload.policy_failure_count !== 0
        || payload.close_failure_count > 1))) return false;
  process.stdout.write(
    `[candidate-lifecycle-diagnostic-safe] journey=${identity.id}`
    + ` project=${identity.projectName} phase=${payload.phase}`
    + ` primary_failure_present=${payload.primary_failure_present}`
    + ` logout_failures=${payload.logout_failure_count}`
    + ` policy_failures=${payload.policy_failure_count}`
    + ` close_failures=${payload.close_failure_count}\n`,
  );
  return true;
}

function safeRscDrainDiagnostic(line, identity) {
  if (!line.startsWith(RSC_DRAIN_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > RSC_DRAIN_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(RSC_DRAIN_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, RSC_DRAIN_DIAGNOSTIC_KEYS)
    || payload.project !== identity.projectName
    || !PUBLIC_PROJECTS.includes(payload.project)
    || !RSC_DRAIN_JOURNEYS.has(payload.journey)
    || identity.id !== `${payload.journey}@${payload.project}`
    || payload.browser !== (payload.project === "iphone-13-webkit" ? "webkit" : "chromium")
    || !RSC_DRAIN_CHECKPOINTS.has(payload.checkpoint)
    || !RSC_DRAIN_PHASES.has(payload.phase)
    || !RSC_DRAIN_ABORT_KINDS.has(payload.abort_kind)
    || payload.timeout_ms !== 10_000
    || !boundedCount(payload.elapsed_ms, 10_000)
    || !boundedCount(payload.initial_pending_count, 512)
    || !boundedCount(payload.current_pending_count, 512)
    || !boundedCount(payload.observed_request_count, 512)
    || !boundedCount(payload.response_headers_received_count, 512)
    || !boundedCount(payload.body_pending_count, 512)
    || !boundedCount(payload.prefetch_hint_count, 512)
    || !boundedCount(payload.terminal_event_count, 512)
    || !boundedCount(payload.request_failure_count, 512)
    || !boundedCount(payload.policy_failure_count)
    || typeof payload.policy_failures_truncated !== "boolean"
    || typeof payload.ledger_overflow !== "boolean"
    || !boundedCount(payload.stable_empty_frames, 2)) return false;
  if ((payload.abort_kind === "request_failure" && payload.request_failure_count < 1)
    || (payload.abort_kind === "policy_failure"
      && payload.policy_failure_count < 1 && payload.policy_failures_truncated !== true)
    || (payload.abort_kind === "ledger_overflow" && payload.ledger_overflow !== true)) return false;
  if (payload.initial_pending_count > payload.observed_request_count
    || payload.current_pending_count > payload.observed_request_count
    || payload.response_headers_received_count > payload.observed_request_count
    || payload.body_pending_count > payload.current_pending_count
    || payload.body_pending_count > payload.response_headers_received_count
    || payload.prefetch_hint_count > payload.observed_request_count
    || payload.terminal_event_count > payload.observed_request_count) return false;
  process.stdout.write(
    `[candidate-rsc-drain-diagnostic-safe] journey=${identity.id}`
    + ` project=${payload.project} browser=${payload.browser}`
    + ` checkpoint=${payload.checkpoint} phase=${payload.phase} abort=${payload.abort_kind}`
    + ` elapsed_ms=${payload.elapsed_ms} timeout_ms=${payload.timeout_ms}`
    + ` pending_start=${payload.initial_pending_count}`
    + ` pending_current=${payload.current_pending_count}`
    + ` observed=${payload.observed_request_count}`
    + ` response_headers=${payload.response_headers_received_count}`
    + ` body_pending=${payload.body_pending_count}`
    + ` prefetch_hint=${payload.prefetch_hint_count}`
    + ` terminal_events=${payload.terminal_event_count}`
    + ` request_failures=${payload.request_failure_count}`
    + ` policy_failures=${payload.policy_failure_count}`
    + ` policy_failures_truncated=${payload.policy_failures_truncated}`
    + ` ledger_overflow=${payload.ledger_overflow}`
    + ` stable_empty_frames=${payload.stable_empty_frames}\n`,
  );
  return true;
}

function safeTournamentListRscFailureDiagnostic(line, identity) {
  if (!line.startsWith(TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_KEYS)
    || payload.project !== identity.projectName
    || !PUBLIC_PROJECTS.includes(payload.project)
    || payload.journey !== "candidate:anonymous-public-routes"
    || identity.id !== `${payload.journey}@${payload.project}`
    || !TOURNAMENT_LIST_RSC_FAILURE_PHASES.has(payload.phase)
    || !TOURNAMENT_LINK_PHASES.has(payload.first_link_start)
    || !TOURNAMENT_LINK_PHASES.has(payload.first_link_failure)
    || !TOURNAMENT_FLIGHT_KINDS.has(payload.first_flight)
    || (payload.failure_count === 0 && (
      payload.first_link_start !== "unavailable" || payload.first_link_failure !== "unavailable"
      || payload.first_flight !== "unavailable"
    ))
    || !TOURNAMENT_LIST_RSC_FAILURE_CATEGORIES.has(payload.category)
    || !boundedCount(payload.failure_count, 512)
    || !boundedCount(payload.captured_drain_failure_count, 512)
    || !boundedCount(payload.outside_drain_failure_count, 512)
    || !boundedCount(payload.expected_cancellation_count, 512)
    || !boundedCount(payload.policy_failure_count)
    || typeof payload.truncated !== "boolean"
    || payload.failure_count !== payload.captured_drain_failure_count + payload.outside_drain_failure_count
    || (payload.category === "unexpected_request_failure" && payload.failure_count < 1)
    || (payload.category === "counter_saturated" && payload.truncated !== true)) return false;
  const expectedPhase = payload.captured_drain_failure_count > 0 && payload.outside_drain_failure_count > 0
    ? "multiple"
    : payload.captured_drain_failure_count > 0
      ? "captured_drain_snapshot"
      : payload.outside_drain_failure_count > 0
        ? "outside_captured_drain"
        : "failure_event_ledger";
  if (payload.phase !== expectedPhase
    || (payload.category === "unexpected_request_failure" && payload.truncated)
    || (payload.phase === "failure_event_ledger"
      && (payload.failure_count !== 0 || payload.expected_cancellation_count < 1))) return false;
  return `[candidate-tournament-list-rsc-failure-safe] journey=${identity.id}`
    + ` project=${payload.project} phase=${payload.phase} category=${payload.category}`
    + ` first_link_start=${payload.first_link_start} first_link_failure=${payload.first_link_failure}`
    + ` first_flight=${payload.first_flight}`
    + ` failures=${payload.failure_count}`
    + ` captured_drain_failures=${payload.captured_drain_failure_count}`
    + ` outside_drain_failures=${payload.outside_drain_failure_count}`
    + ` expected_cancellations=${payload.expected_cancellation_count}`
    + ` policy_failures=${payload.policy_failure_count} truncated=${payload.truncated}\n`;
}

function safeRequestFailureDiagnostic(line, identity) {
  if (!line.startsWith(REQUEST_FAILURE_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > REQUEST_FAILURE_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(REQUEST_FAILURE_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, REQUEST_FAILURE_DIAGNOSTIC_KEYS)
    || payload.project !== identity.projectName
    || typeof payload.journey !== "string"
    || identity.id !== `${payload.journey}@${payload.project}`
    || payload.checkpoint !== "policy_requests"
    || !Number.isSafeInteger(payload.failure_count)
    || payload.failure_count < 1
    || payload.failure_count > 255
    || typeof payload.truncated !== "boolean"
    || !Array.isArray(payload.failures)
    || payload.failures.length < 1
    || payload.failures.length > 8) return false;

  let reportedFailureCount = 0;
  for (const failure of payload.failures) {
    if (!exactKeys(failure, REQUEST_FAILURE_ENTRY_KEYS)
      || !REQUEST_FAILURE_FAMILIES.has(failure.family)
      || !REQUEST_FAILURE_RESOURCE_TYPES.has(failure.resource_type)
      || typeof failure.is_navigation !== "boolean"
      || !REQUEST_FAILURE_KINDS.has(failure.failure)
      || !REQUEST_FAILURE_OWNERSHIPS.has(failure.ownership)
      || !REQUEST_FAILURE_METHODS.has(failure.method)
      || !REQUEST_FAILURE_DEPARTURE_CHECKPOINTS.has(failure.departure_checkpoint)
      || !REQUEST_FAILURE_DEPARTURE_ACTIONS.has(failure.departure_action)
      || !REQUEST_FAILURE_DEPARTURE_RESULTS.has(failure.departure_result)
      || !REQUEST_FAILURE_PAGE_RELATIONS.has(failure.page_relation)
      || !REQUEST_FAILURE_FRAME_RELATIONS.has(failure.frame_relation)
      || !REQUEST_FAILURE_TARGET_RELATIONS.has(failure.target_relation)
      || (failure.departure_checkpoint === "none"
        ? failure.departure_action !== "not_applicable"
          || failure.departure_result !== "not_applicable"
          || failure.target_relation !== "not_applicable"
        : failure.departure_action === "not_applicable"
          || failure.departure_result === "not_applicable"
          || failure.target_relation === "not_applicable")
      || !boundedCount(failure.count, 255)
      || failure.count < 1) return false;
    reportedFailureCount += failure.count;
  }
  if (payload.truncated
    ? reportedFailureCount > payload.failure_count
    : reportedFailureCount !== payload.failure_count) return false;

  const failures = payload.failures.map((failure) => (
    `${failure.family}:${failure.resource_type}:${failure.is_navigation ? "navigation" : "subresource"}`
    + `:${failure.failure}:${failure.count}:${failure.ownership}:${failure.method}`
    + `:${failure.departure_checkpoint}:${failure.departure_action}:${failure.departure_result}`
    + `:${failure.page_relation}:${failure.frame_relation}:${failure.target_relation}`
  )).join(",");
  return `[candidate-request-failure-safe] journey=${identity.id}`
    + ` checkpoint=policy_requests failure_count=${payload.failure_count}`
    + ` truncated=${payload.truncated} failures=${failures}\n`;
}

function writeProfileSelectionDiagnostic(line, identity) {
  const expectedIdentity = "candidate:user-workflow@desktop-chromium";
  if (identity.id !== expectedIdentity
    || !line.startsWith(PROFILE_SELECTION_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > PROFILE_SELECTION_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(PROFILE_SELECTION_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, PROFILE_SELECTION_DIAGNOSTIC_KEYS)
    || payload.project !== "desktop-chromium"
    || payload.journey !== "candidate:user-workflow"
    || payload.checkpoint !== "hero_selection") return false;

  const validBooleanVector = (value) => Array.isArray(value)
    && value.length === 3
    && value.every((entry) => typeof entry === "boolean");
  const validLocatorVector = (value) => Array.isArray(value)
    && value.length === 3
    && value.every((entry) => boundedCount(entry, 8));
  const validSelectedVector = (value) => Array.isArray(value)
    && value.length === 3
    && value.every((entry) => typeof entry === "boolean" || entry === "unavailable");
  if (!(payload.pool_count === "unavailable" || boundedCount(payload.pool_count, 12))
    || !(payload.pool_membership === "unavailable" || validBooleanVector(payload.pool_membership))
    || !(payload.locator_counts === "unavailable" || validLocatorVector(payload.locator_counts))
    || !validSelectedVector(payload.selected_flags)
    || !(payload.selected_badge_count === "unavailable" || boundedCount(payload.selected_badge_count, 3))) return false;
  if (payload.pool_count === "unavailable" && payload.pool_membership !== "unavailable") return false;
  if (Number.isSafeInteger(payload.pool_count)
    && Array.isArray(payload.pool_membership)
    && payload.pool_membership.filter(Boolean).length > payload.pool_count) return false;
  if (payload.locator_counts === "unavailable") {
    if (!payload.selected_flags.every((flag) => flag === "unavailable")
      || payload.selected_badge_count !== "unavailable") return false;
  } else {
    for (const [index, count] of payload.locator_counts.entries()) {
      if (count !== 1 && payload.selected_flags[index] !== "unavailable") return false;
    }
  }

  const safeVector = (value) => Array.isArray(value) ? value.join(",") : value;
  process.stdout.write(
    `[candidate-profile-selection-safe] journey=${identity.id} checkpoint=hero_selection`
    + ` pool_count=${payload.pool_count}`
    + ` pool_membership=${safeVector(payload.pool_membership)}`
    + ` locator_counts=${safeVector(payload.locator_counts)}`
    + ` selected_flags=${safeVector(payload.selected_flags)}`
    + ` selected_badge_count=${payload.selected_badge_count}\n`,
  );
  return true;
}

function writeApiStatusDiagnostic(line, identity) {
  if (identity.id !== "candidate:user-workflow@desktop-chromium"
    || !line.startsWith(API_STATUS_DIAGNOSTIC_PREFIX)
    || line.includes("\r")
    || Buffer.byteLength(`${line}\n`, "utf8") > API_STATUS_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(API_STATUS_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!exactKeys(payload, API_STATUS_DIAGNOSTIC_KEYS)
    || payload.project !== "desktop-chromium"
    || payload.journey !== "candidate:user-workflow"
    || !API_STATUS_OPERATIONS.has(payload.operation)
    || !Number.isSafeInteger(payload.expected_status)
    || payload.expected_status < 100
    || payload.expected_status > 599
    || !Number.isSafeInteger(payload.actual_status)
    || payload.actual_status < 100
    || payload.actual_status > 599) return false;
  process.stdout.write(
    `[candidate-api-status-safe] journey=${identity.id} project=desktop-chromium`
    + ` operation=${payload.operation} expected_status=${payload.expected_status}`
    + ` actual_status=${payload.actual_status}\n`,
  );
  return true;
}

function consumeAuthDiagnosticLines(state, text, identity) {
  let offset = 0;
  while (offset < text.length) {
    const newline = text.indexOf("\n", offset);
    const end = newline === -1 ? text.length : newline;
    const segment = text.slice(offset, end);
    if (!state.dropping) {
      const size = Buffer.byteLength(segment, "utf8");
      if (state.bytes + size + (newline === -1 ? 0 : 1) > AUTH_DIAGNOSTIC_MAX_BYTES) {
        state.line = "";
        state.bytes = 0;
        state.dropping = newline === -1;
      } else {
        state.line += segment;
        state.bytes += size;
        if (newline !== -1) {
          if (writeAuthDiagnostic(state.line, identity)) return true;
          state.line = "";
          state.bytes = 0;
        }
      }
    } else if (newline !== -1) {
      state.dropping = false;
    }
    if (newline === -1) break;
    offset = newline + 1;
  }
  return false;
}

function consumeImageDiagnosticLines(state, text, identity) {
  let offset = 0;
  while (offset < text.length) {
    const newline = text.indexOf("\n", offset);
    const end = newline === -1 ? text.length : newline;
    const segment = text.slice(offset, end);
    if (!state.dropping) {
      const size = Buffer.byteLength(segment, "utf8");
      if (state.bytes + size + (newline === -1 ? 0 : 1) > IMAGE_DIAGNOSTIC_MAX_BYTES) {
        state.line = "";
        state.bytes = 0;
        state.dropping = newline === -1;
      } else {
        state.line += segment;
        state.bytes += size;
        if (newline !== -1) {
          if (writeImageDiagnostic(state.line, identity)) return true;
          state.line = "";
          state.bytes = 0;
        }
      }
    } else if (newline !== -1) {
      state.dropping = false;
    }
    if (newline === -1) break;
    offset = newline + 1;
  }
  return false;
}

function consumeLifecycleDiagnosticLines(state, text, identity, remaining) {
  let offset = 0;
  let accepted = 0;
  while (offset < text.length) {
    const newline = text.indexOf("\n", offset);
    const end = newline === -1 ? text.length : newline;
    const segment = text.slice(offset, end);
    if (!state.dropping) {
      const size = Buffer.byteLength(segment, "utf8");
      if (state.bytes + size + (newline === -1 ? 0 : 1) > LIFECYCLE_DIAGNOSTIC_MAX_BYTES) {
        state.line = "";
        state.bytes = 0;
        state.dropping = newline === -1;
      } else {
        state.line += segment;
        state.bytes += size;
        if (newline !== -1) {
          if (accepted < remaining && writeLifecycleDiagnostic(state.line, identity)) accepted += 1;
          state.line = "";
          state.bytes = 0;
        }
      }
    } else if (newline !== -1) {
      state.dropping = false;
    }
    if (newline === -1) break;
    offset = newline + 1;
  }
  return accepted;
}

function consumeBoundedDiagnosticLines(state, text, identity, remaining, maxBytes, writer, onRejected = null) {
  let offset = 0;
  let accepted = 0;
  while (offset < text.length) {
    const newline = text.indexOf("\n", offset);
    const end = newline === -1 ? text.length : newline;
    const segment = text.slice(offset, end);
    if (!state.dropping) {
      const size = Buffer.byteLength(segment, "utf8");
      if (state.bytes + size + (newline === -1 ? 0 : 1) > maxBytes) {
        const rejectedLine = `${state.line}${segment}`;
        if (accepted < remaining && rejectedLine.startsWith(POLICY_STATE_DIAGNOSTIC_PREFIX)
          && onRejected?.(identity, "oversize")) accepted += 1;
        state.line = "";
        state.bytes = 0;
        state.dropping = newline === -1;
      } else {
        state.line += segment;
        state.bytes += size;
        if (newline !== -1) {
          if (accepted < remaining && writer(state.line, identity)) accepted += 1;
          state.line = "";
          state.bytes = 0;
        }
      }
    } else if (newline !== -1) {
      state.dropping = false;
    }
    if (newline === -1) break;
    offset = newline + 1;
  }
  return accepted;
}

async function settleCandidateLifecycle(contexts, logout, assertPolicy, primaryFailurePresent, onFailure) {
  const logoutResults = await Promise.allSettled(contexts.map(async (context) => logout(context)));
  const policyResults = await Promise.allSettled(contexts.map(async (context) => assertPolicy(context)));
  const closeResults = await Promise.allSettled(contexts.map(async (context) => context.close()));
  const failures = {
    logout_failure_count: logoutResults.filter((result) => result.status === "rejected").length,
    policy_failure_count: policyResults.filter((result) => result.status === "rejected").length,
    close_failure_count: closeResults.filter((result) => result.status === "rejected").length,
  };
  const failureCount = failures.logout_failure_count
    + failures.policy_failure_count
    + failures.close_failure_count;
  if (failureCount > 0) {
    try { onFailure(failures); } catch { /* diagnostics cannot replace the primary result */ }
    if (!primaryFailurePresent) throw new Error("Candidate user workflow cleanup failed.");
  }
  return failures;
}

function createCandidateRequestCancellationTracker(origin) {
  let allowedOrigin = null;
  try { allowedOrigin = new URL(origin).origin; } catch { /* fail closed for invalid origins */ }
  const inFlightRequests = new Map();
  const activeScopesByPage = new Map();
  const scopeRecords = new WeakMap();
  let contextCleared = false;
  const isObjectIdentity = (value) => value !== null
    && (typeof value === "object" || typeof value === "function");

  function isRecognizedCancellation(engine, errorText) {
    if (typeof errorText !== "string") return false;
    if (engine === "chromium") return errorText === "net::ERR_ABORTED";
    if (engine === "webkit") return errorText.includes("cancelled");
    return false;
  }

  function requestStarted(pageKey, requestKey, details) {
    if (contextCleared || !isObjectIdentity(pageKey) || !isObjectIdentity(requestKey)
      || !allowedOrigin || inFlightRequests.has(requestKey)
      || !details || typeof details.url !== "string"
      || typeof details.isNavigation !== "boolean") return false;
    let requestUrl = null;
    try { requestUrl = new URL(details.url); } catch { /* fail closed for malformed URLs */ }
    if (!requestUrl) return false;
    if (details.isNavigation) {
      inFlightRequests.set(requestKey, {
        pageKey,
        isNavigation: true,
        ownership: "navigation",
        ownerScope: null,
        optionalNextPrefetch: false,
        cancellationConsumed: false,
      });
      return true;
    }
    if (requestUrl.origin !== allowedOrigin) return false;
    const activeScope = activeScopesByPage.get(pageKey);
    inFlightRequests.set(requestKey, {
      pageKey,
      isNavigation: false,
      ownership: activeScope ? `started_during_${activeScope.action}` : "outside_action",
      ownerScope: null,
      optionalNextPrefetch: isOptionalNextPrefetch(requestUrl, details),
      cancellationConsumed: false,
    });
    return true;
  }

  function isOptionalNextPrefetch(requestUrl, details) {
    const excludedPrefixes = ["/api/v1", "/_next", "/assets"];
    if (excludedPrefixes.some((prefix) => (
      requestUrl.pathname === prefix || requestUrl.pathname.startsWith(`${prefix}/`)
    ))) return false;
    if (details.method !== "GET"
      || details.resourceType !== "fetch"
      || details.rscHeader !== "1"
      || !["1", "2", "3"].includes(details.prefetchTier)
      || typeof details.hasSegmentPrefetch !== "boolean"
      || typeof details.hasStateTree !== "boolean") return false;
    if (details.prefetchTier === "1") {
      return details.hasSegmentPrefetch || details.hasStateTree;
    }
    return details.hasStateTree;
  }

  function requestFinished(requestKey) {
    if (contextCleared) return false;
    const request = inFlightRequests.get(requestKey);
    if (!request) return false;
    inFlightRequests.delete(requestKey);
    request.ownerScope?.requestKeys.delete(requestKey);
    return true;
  }

  function beginOwnedAction(pageKey, action) {
    if (contextCleared || !isObjectIdentity(pageKey) || !["navigation", "page_close"].includes(action)) return null;
    if (activeScopesByPage.has(pageKey)) {
      throw new Error("Candidate request cancellation scope is already active.");
    }
    const requestKeys = new Set();
    const scope = { pageKey, action, requestKeys, active: true };
    for (const [requestKey, request] of inFlightRequests) {
      if (request.pageKey === pageKey
        && !request.isNavigation
        && request.ownership === "outside_action"
        && request.ownerScope === null) {
        request.ownership = "captured_active";
        request.ownerScope = scope;
        requestKeys.add(requestKey);
      }
    }
    const token = Object.freeze({});
    scopeRecords.set(token, scope);
    activeScopesByPage.set(pageKey, scope);
    return token;
  }

  function endOwnedAction(token) {
    if (!isObjectIdentity(token)) return false;
    const scope = scopeRecords.get(token);
    if (!scope?.active || activeScopesByPage.get(scope.pageKey) !== scope) return false;
    scope.active = false;
    for (const requestKey of scope.requestKeys) {
      const request = inFlightRequests.get(requestKey);
      if (request?.ownerScope === scope && request.ownership === "captured_active") {
        request.ownership = "captured_closed";
      }
    }
    activeScopesByPage.delete(scope.pageKey);
    return true;
  }

  function isExpectedCancellation(requestKey, engine, errorText) {
    const request = inFlightRequests.get(requestKey);
    if (!request || !isRecognizedCancellation(engine, errorText)) return false;
    const capturedByOwnedAction = request.ownerScope
      && ["captured_active", "captured_closed"].includes(request.ownership);
    if (request.cancellationConsumed || (!capturedByOwnedAction && !request.optionalNextPrefetch)) return false;
    request.cancellationConsumed = true;
    return true;
  }

  function failureOwnership(requestKey) {
    return inFlightRequests.get(requestKey)?.ownership ?? "untracked";
  }

  function clearContext() {
    contextCleared = true;
    for (const scope of activeScopesByPage.values()) {
      scope.active = false;
      scope.requestKeys.clear();
    }
    activeScopesByPage.clear();
    for (const [requestKey, request] of inFlightRequests) {
      request.ownerScope?.requestKeys.delete(requestKey);
    }
    inFlightRequests.clear();
  }

  return Object.freeze({
    requestStarted,
    requestFinished,
    beginOwnedAction,
    endOwnedAction,
    failureOwnership,
    clearContext,
    isRecognizedCancellation,
    isExpectedCancellation,
  });
}

const CANDIDATE_INVITE_FLIGHT_TIMEOUT_MS = 15_000;

function isCandidateInviteFlightRequest(request, page, expected) {
  try {
    const requestUrl = new URL(request.url());
    const headers = request.headers();
    const inviteCodes = requestUrl.searchParams.getAll("invite_code");
    const frameworkParams = [...requestUrl.searchParams.keys()]
      .filter((key) => key !== "invite_code" && key !== "_rsc");
    return request.method() === "GET"
      && request.resourceType() === "fetch"
      && request.isNavigationRequest() === false
      && request.frame() === page.mainFrame()
      && headers.rsc === "1"
      && requestUrl.origin === expected.origin
      && requestUrl.pathname === expected.pathname
      && inviteCodes.length === 1
      && inviteCodes[0] === expected.inviteCode
      && requestUrl.searchParams.getAll("_rsc").length <= 1
      && frameworkParams.length === 0
      && !Object.prototype.hasOwnProperty.call(headers, "next-router-prefetch")
      && !Object.prototype.hasOwnProperty.call(headers, "next-router-segment-prefetch");
  } catch {
    return false;
  }
}

function waitForCandidateInviteFlight(page, expected, timeoutMs = CANDIDATE_INVITE_FLIGHT_TIMEOUT_MS, timers = globalThis) {
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > CANDIDATE_INVITE_FLIGHT_TIMEOUT_MS) {
    throw new TypeError("Candidate invite Flight wait timeout is invalid.");
  }
  let resolveResult;
  let outcome;
  let trackedRequest;
  let receivedHeaders = false;
  let timer;
  const promise = new Promise((resolve) => { resolveResult = resolve; });
  const finish = (result) => {
    if (outcome !== undefined) return outcome;
    outcome = result;
    timers.clearTimeout(timer);
    try { page.off("request", onRequest); } catch { /* detached pages still release the wait */ }
    try { page.off("response", onResponse); } catch { /* detached pages still release the wait */ }
    try { page.off("requestfailed", onRequestFailed); } catch { /* detached pages still release the wait */ }
    resolveResult(outcome);
    return outcome;
  };
  // A second router request can have the same URL. Only the first matching
  // request can supply headers, completion or a terminal failure for this wait.
  const onRequest = (request) => {
    if (!trackedRequest && isCandidateInviteFlightRequest(request, page, expected)) trackedRequest = request;
  };
  const onResponse = async (response) => {
    if (outcome !== undefined || receivedHeaders || !trackedRequest || response.request() !== trackedRequest) return;
    receivedHeaders = true;
    if (response.status() !== 200) {
      finish("http_non_200");
      return;
    }
    timers.clearTimeout(timer);
    timer = timers.setTimeout(() => finish("finish_timeout"), timeoutMs);
    try {
      const finished = await response.finished();
      finish(finished === null ? "completed" : "finish_non_null");
    } catch {
      finish("finish_rejected");
    }
  };
  const onRequestFailed = (request) => {
    if (trackedRequest && request === trackedRequest) {
      finish(receivedHeaders ? "request_failed_after_headers" : "request_failed_before_headers");
    }
  };
  page.on("request", onRequest);
  page.on("response", onResponse);
  page.on("requestfailed", onRequestFailed);
  timer = timers.setTimeout(() => finish("headers_timeout"), timeoutMs);
  return {
    promise,
    cancel: () => finish("cancelled"),
  };
}

function errorChains(result) {
  const errors = Array.isArray(result?.errors) ? result.errors.slice(0, 4) : [];
  if (!errors.length && result?.error && typeof result.error === "object") errors.push(result.error);
  return errors.map((root) => {
    const chain = [];
    const seen = new Set();
    let current = root;
    for (let depth = 0; depth < 4 && current && typeof current === "object" && !seen.has(current); depth += 1) {
      chain.push(current);
      seen.add(current);
      current = current.cause;
    }
    return chain;
  }).filter((chain) => chain.length > 0);
}

function errorText(chain) {
  const parts = [];
  let size = 0;
  for (const error of chain) {
    for (const value of [error?.message, error?.stack]) {
      if (typeof value !== "string" || size >= 8192) continue;
      const bounded = value.slice(0, 8192 - size);
      parts.push(bounded);
      size += bounded.length;
    }
  }
  return parts.join("\n");
}

function errorMessages(chain) {
  const parts = [];
  let size = 0;
  for (const error of chain) {
    const value = error?.message;
    if (typeof value !== "string" || size >= 8192) continue;
    const bounded = value.slice(0, 8192 - size);
    parts.push(bounded);
    size += bounded.length;
  }
  return parts.join("\n");
}

function safeResultStatus(value) {
  return RESULT_STATUSES.has(value) ? value : "other";
}

function errorCount(result) {
  const errors = Array.isArray(result?.errors) ? result.errors : [];
  const rawCount = errors.length || (result?.error && typeof result.error === "object"
    && !Array.isArray(result.error) ? 1 : 0);
  return {
    count: Math.min(rawCount, 4),
    truncated: rawCount > 4,
  };
}

function errorClass(chain) {
  const name = chain?.[0]?.name;
  if (typeof name !== "string" || !name) return "unavailable";
  return FAILURE_ERROR_CLASS_MAP.get(name) ?? "other";
}

function failureReason(result, chain, messages) {
  const status = safeResultStatus(result?.status);
  if (chain?.some((error) => error?.message === CANDIDATE_CLEANUP_FAILURE)) return "cleanup_failure";
  if (chain?.some((error) => error?.name === "TargetClosedError")
    || /Target page, context or browser has been closed|\bTarget closed\b/iu.test(messages)) return "target_closed";
  if (/\bPage has been closed\b|\bPage closed\b/iu.test(messages)) return "page_closed";
  if (/\bBrowser has been closed\b|\bBrowser closed\b/iu.test(messages)) return "browser_closed";
  if (/Worker process exited unexpectedly/iu.test(messages)) return "worker_exit";
  if (/JSON\.parse|Unexpected end of JSON input|JSON at position/iu.test(messages)) return "json_parse";
  if (status === "timedOut" || chain?.some((error) => error?.name === "TimeoutError")
    || /\btimeout\b|\btimed out\b|\bETIMEDOUT\b/iu.test(messages)) return "timeout";
  const hasDetail = chain?.some((error) => [error?.message, error?.stack]
    .some((value) => typeof value === "string" && value.length > 0));
  return hasDetail ? "other" : "no_error_detail";
}

function candidateSourceLocation(chain, expectedSourceFile) {
  if (typeof expectedSourceFile !== "string" || !path.isAbsolute(expectedSourceFile)) return null;
  const expected = path.normalize(expectedSourceFile);
  for (const error of chain) {
    const location = error?.location;
    if (!location || typeof location.file !== "string" || !path.isAbsolute(location.file)
      || path.normalize(location.file) !== expected
      || !Number.isSafeInteger(location.line) || location.line < 1 || location.line > 10000
      || !Number.isSafeInteger(location.column) || location.column < 1 || location.column > 2000) {
      continue;
    }
    return `candidate-acceptance.spec.ts:${location.line}:${location.column}`;
  }
  return null;
}

function classifyFailure(detail) {
  const families = [
    ["browsermissing", /executable.{0,100}(?:does not exist|doesn['’]t exist|not found|missing)|(?:does not exist|doesn['’]t exist|not found).{0,100}executable/iu],
    ["dependency", /missing dependencies to run browsers|shared libraries?.{0,100}not found|lib[\w+.-]+\.so(?:\.\d+)?|cannot open shared object file/iu],
    ["launch", /browserType\.launch|failed to launch (?:the )?browser|browser process.{0,80}(?:exit|closed)|launching browser/iu],
    ["tls", /ERR_CERT_|certificate.{0,80}(?:authority|invalid|trusted)|\bTLS\b|\bSSL_(?:PROTOCOL|HANDSHAKE)/iu],
    ["dns", /ERR_NAME_NOT_RESOLVED|ENOTFOUND|EAI_AGAIN|DNS_PROBE|name or service not known/iu],
    ["connection_refused", /ERR_CONNECTION_REFUSED|ECONNREFUSED|connection refused/iu],
    ["timeout", /timeout|timed out|ETIMEDOUT|deadline exceeded/iu],
    ["assertion", /expect\(|AssertionError|expect.{0,100}(?:failed|expected)|to(?:Be|Have|Contain|Equal|Match|Throw)/iu],
    ["navigation", /page\.goto|navigation|net::ERR_(?:ABORTED|FAILED)/iu],
    ["config", /configuration|config\.|no tests found|invalid.{0,80}(?:project|base.?url|config)/iu],
    ["connectivity", /net::ERR_|ECONNRESET|ENETUNREACH|socket hang up|fetch failed|network.{0,80}(?:error|failed)/iu],
  ];
  const family = families.find(([, pattern]) => pattern.test(detail))?.[0] ?? "other";
  let stage = "test_execution";
  if (["browsermissing", "dependency", "launch"].includes(family)) stage = "browser_startup";
  else if (["tls", "dns", "connection_refused", "navigation", "connectivity"].includes(family)) stage = "page_navigation";
  else if (family === "assertion") stage = "assertion";
  else if (family === "config") stage = "configuration";
  else if (family === "timeout" && /page\.goto|navigation/iu.test(detail)) stage = "page_navigation";
  return { stage, family };
}

function launchReason(detail) {
  const reasons = [
    ["sandbox_denied", /Chromium sandboxing failed|No usable sandbox!?|crbug\.com\/(?:357670|638180)/iu],
    ["namespace_denied", /(?:user )?namespaces?.{0,80}(?:disabled|blocked|not permitted|denied|failed)|namespace.{0,80}(?:not permitted|denied|failed)/iu],
    ["permission_denied", /operation not permitted|permission denied|access denied|\bEACCES\b|\bEPERM\b/iu],
    ["host_dependencies_missing", /Host system is missing dependencies to run browsers/iu],
    ["shared_library_missing", /shared libraries?.{0,100}(?:not found|cannot open)|lib[\w+.-]+\.so(?:\.\d+)?|cannot open shared object file/iu],
    ["executable_missing", /executable.{0,100}(?:does not exist|doesn['’]t exist|not found|missing)/iu],
    ["process_exit", /browser process.{0,80}(?:exit|closed)|process exited(?: with code)?|failed to launch browser process/iu],
  ];
  return reasons.find(([, pattern]) => pattern.test(detail))?.[0] ?? "unclassified";
}

function failureDetails(result, expectedSourceFile) {
  const candidates = errorChains(result).map((chain) => {
    const detail = errorText(chain);
    return {
      ...classifyFailure(detail),
      source: candidateSourceLocation(chain, expectedSourceFile),
      detail,
      chain,
    };
  });
  const selected = candidates.find((candidate) => candidate.family !== "other" || candidate.source)
    ?? candidates[0];
  const chain = selected?.chain ?? [];
  const detail = selected?.detail ?? "";
  const messages = errorMessages(chain);
  const counts = errorCount(result);
  const diagnostic = {
    stage: selected?.stage ?? "test_execution",
    family: selected?.family ?? "other",
    status: safeResultStatus(result?.status),
    errorCount: counts.count,
    errorCountTruncated: counts.truncated,
    errorClass: errorClass(chain),
    reason: failureReason(result, chain, messages),
  };
  if (!FAILURE_ERROR_CLASSES.has(diagnostic.errorClass)) diagnostic.errorClass = "other";
  if (!FAILURE_REASONS.has(diagnostic.reason)) diagnostic.reason = "other";
  if (!selected) return diagnostic;
  if (selected.source) diagnostic.source = selected.source;
  if (selected.stage === "browser_startup") diagnostic.launchReason = launchReason(selected.detail);
  return diagnostic;
}

function caseOutcome(test) {
  try {
    const outcome = typeof test?.outcome === "function" ? test.outcome() : null;
    return TEST_OUTCOMES.has(outcome) ? outcome : "unknown";
  } catch {
    return "unknown";
  }
}

function isPassed(record) {
  return record.outcome === "passed"
    && record.expected === "passed"
    && record.caseOutcome === "expected"
    && record.retry === 0;
}

class CandidateQaReporter {
  constructor(options) {
    this.outputFile = options.outputFile;
    this.sourceSha = options.sourceSha;
    this.runId = options.runId;
    this.releaseSlug = options.releaseSlug;
    this.publicFixtureManifestSha256 = options.publicFixtureManifestSha256;
    this.publicSourceId = options.publicSourceId;
    this.candidateSourceFile = options.candidateSourceFile;
    this.tests = new Map();
    this.authDiagnosticBuffers = new Map();
    this.authDiagnosticsSeen = new Set();
    this.imageDiagnosticBuffers = new Map();
    this.imageDiagnosticsSeen = new Set();
    this.cspProbeDiagnosticBuffers = new Map();
    this.cspPendingDiagnostics = new Map();
    this.cspProbeDiagnosticsSeen = new Set();
    this.policyStateDiagnosticBuffers = new Map();
    this.policyStatePendingDiagnostics = new Map();
    this.policyStateDiagnosticCounts = new Map();
    this.workflowCheckpointDiagnosticBuffers = new Map();
    this.workflowCheckpointPendingDiagnostics = new Map();
    this.workflowCheckpointDiagnosticsSeen = new Set();
    this.workflowCleanupDiagnosticBuffers = new Map();
    this.workflowCleanupPendingDiagnostics = new Map();
    this.workflowCleanupDiagnosticsSeen = new Set();
    this.adminDenialDiagnosticBuffers = new Map();
    this.adminDenialPendingDiagnostics = new Map();
    this.adminDenialDiagnosticsSeen = new Set();
    this.pageImageStateDiagnosticBuffers = new Map();
    this.pageImageStatePendingDiagnostics = new Map();
    this.lifecycleDiagnosticBuffers = new Map();
    this.lifecycleDiagnosticCounts = new Map();
    this.rscDrainDiagnosticBuffers = new Map();
    this.rscDrainDiagnosticCounts = new Map();
    this.rscDrainPendingDiagnostics = new Map();
    this.tournamentListRscFailureDiagnosticBuffers = new Map();
    this.tournamentListRscFailureDiagnosticCounts = new Map();
    this.tournamentListRscFailurePendingDiagnostics = new Map();
    this.requestFailureDiagnosticBuffers = new Map();
    this.requestFailureDiagnosticCounts = new Map();
    this.requestFailurePendingDiagnostics = new Map();
    this.profileSelectionDiagnosticBuffers = new Map();
    this.profileSelectionDiagnosticCounts = new Map();
    this.apiStatusDiagnosticBuffers = new Map();
    this.apiStatusDiagnosticCounts = new Map();
  }

  onStdOut(chunk, test) {
    const identity = testIdentity(test);
    if (!identity) return;
    const text = Buffer.isBuffer(chunk) ? chunk.toString("utf8") : typeof chunk === "string" ? chunk : "";
    if (!text) return;
    if (!this.authDiagnosticsSeen.has(identity.id)) {
      const authState = this.authDiagnosticBuffers.get(identity.id) ?? { line: "", bytes: 0, dropping: false };
      if (consumeAuthDiagnosticLines(authState, text, identity)) {
        this.authDiagnosticBuffers.delete(identity.id);
        this.authDiagnosticsSeen.add(identity.id);
      } else if (authState.line || authState.dropping) {
        this.authDiagnosticBuffers.set(identity.id, authState);
      } else {
        this.authDiagnosticBuffers.delete(identity.id);
      }
    }
    if (identity.id === `candidate:public-content-rendering@${identity.projectName}`
      && !this.imageDiagnosticsSeen.has(identity.id)) {
      const imageState = this.imageDiagnosticBuffers.get(identity.id) ?? { line: "", bytes: 0, dropping: false };
      if (consumeImageDiagnosticLines(imageState, text, identity)) {
        this.imageDiagnosticBuffers.delete(identity.id);
        this.imageDiagnosticsSeen.add(identity.id);
      } else if (imageState.line || imageState.dropping) {
        this.imageDiagnosticBuffers.set(identity.id, imageState);
      } else {
        this.imageDiagnosticBuffers.delete(identity.id);
      }
    }
    const pageImageStatePending = this.pageImageStatePendingDiagnostics.get(identity.id) ?? [];
    if (identity.id === `candidate:anonymous-public-routes@${identity.projectName}`
      && PUBLIC_PROJECTS.includes(identity.projectName)
      && pageImageStatePending.length < PAGE_IMAGE_STATE_DIAGNOSTIC_LIMIT) {
      const pageImageState = this.pageImageStateDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        pageImageState,
        text,
        identity,
        PAGE_IMAGE_STATE_DIAGNOSTIC_LIMIT - pageImageStatePending.length,
        PAGE_IMAGE_STATE_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeDiagnostic = safePageImageStateDiagnostic(line, eventIdentity);
          if (!safeDiagnostic) return false;
          pageImageStatePending.push(safeDiagnostic);
          return true;
        },
      );
      if (accepted > 0) {
        this.pageImageStatePendingDiagnostics.set(identity.id, pageImageStatePending);
      }
      if (pageImageStatePending.length >= PAGE_IMAGE_STATE_DIAGNOSTIC_LIMIT) {
        this.pageImageStateDiagnosticBuffers.delete(identity.id);
      }
      else if (pageImageState.line || pageImageState.dropping) {
        this.pageImageStateDiagnosticBuffers.set(identity.id, pageImageState);
      } else {
        this.pageImageStateDiagnosticBuffers.delete(identity.id);
      }
    }
    if (identity.id === `candidate:public-content-rendering@${identity.projectName}`
      && !this.cspProbeDiagnosticsSeen.has(identity.id)) {
      const cspProbeState = this.cspProbeDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        cspProbeState,
        text,
        identity,
        CSP_PROBE_DIAGNOSTIC_LIMIT,
        CSP_PROBE_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeCspProbeDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          this.cspPendingDiagnostics.set(eventIdentity.id, safeLine);
          this.cspProbeDiagnosticsSeen.add(eventIdentity.id);
          return true;
        },
      );
      if (accepted > 0) this.cspProbeDiagnosticBuffers.delete(identity.id);
      else if (cspProbeState.line || cspProbeState.dropping) {
        this.cspProbeDiagnosticBuffers.set(identity.id, cspProbeState);
      } else {
        this.cspProbeDiagnosticBuffers.delete(identity.id);
      }
    }
    const policyJourney = identity.id.slice(0, identity.id.lastIndexOf("@"));
    const policyStateLimit = policyStateDiagnosticLimit(policyJourney, identity.projectName);
    const policyStateCount = this.policyStateDiagnosticCounts.get(identity.id) ?? 0;
    const policyStateRemaining = Math.max(0, policyStateLimit - policyStateCount);
    if (policyStateRemaining > 0) {
      const policyState = this.policyStateDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        policyState,
        text,
        identity,
        policyStateRemaining,
        POLICY_STATE_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          if (!line.startsWith(POLICY_STATE_DIAGNOSTIC_PREFIX)) return false;
          let rejectionReason = "top_level";
          let attribution = null;
          const safeLine = safePolicyStateDiagnostic(line, eventIdentity, (reason, safeFields) => {
            rejectionReason = reason;
            attribution = safeFields;
          });
          const pending = this.policyStatePendingDiagnostics.get(eventIdentity.id) ?? [];
          pending.push(safeLine ?? rejectedPolicyStateDiagnostic(
            eventIdentity, rejectionReason, attribution,
          ));
          this.policyStatePendingDiagnostics.set(eventIdentity.id, pending);
          return true;
        },
        (eventIdentity, reason) => {
          const pending = this.policyStatePendingDiagnostics.get(eventIdentity.id) ?? [];
          pending.push(rejectedPolicyStateDiagnostic(eventIdentity, reason));
          this.policyStatePendingDiagnostics.set(eventIdentity.id, pending);
          return true;
        },
      );
      if (accepted > 0) {
        this.policyStateDiagnosticCounts.set(identity.id, policyStateCount + accepted);
      }
      if (policyStateCount + accepted < policyStateLimit && (policyState.line || policyState.dropping)) {
        this.policyStateDiagnosticBuffers.set(identity.id, policyState);
      } else {
        this.policyStateDiagnosticBuffers.delete(identity.id);
      }
    }
    if (identity.id === "candidate:user-workflow@desktop-chromium"
      && !this.workflowCheckpointDiagnosticsSeen.has(identity.id)) {
      const workflowCheckpoint = this.workflowCheckpointDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        workflowCheckpoint,
        text,
        identity,
        WORKFLOW_CHECKPOINT_DIAGNOSTIC_LIMIT,
        WORKFLOW_CHECKPOINT_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeWorkflowCheckpointDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          this.workflowCheckpointPendingDiagnostics.set(eventIdentity.id, safeLine);
          this.workflowCheckpointDiagnosticsSeen.add(eventIdentity.id);
          return true;
        },
      );
      if (accepted > 0) this.workflowCheckpointDiagnosticBuffers.delete(identity.id);
      else if (workflowCheckpoint.line || workflowCheckpoint.dropping) {
        this.workflowCheckpointDiagnosticBuffers.set(identity.id, workflowCheckpoint);
      } else {
        this.workflowCheckpointDiagnosticBuffers.delete(identity.id);
      }
    }
    if (identity.id === "candidate:user-workflow@desktop-chromium"
      && !this.workflowCleanupDiagnosticsSeen.has(identity.id)) {
      const workflowCleanup = this.workflowCleanupDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        workflowCleanup,
        text,
        identity,
        WORKFLOW_CLEANUP_DIAGNOSTIC_LIMIT,
        WORKFLOW_CLEANUP_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeWorkflowCleanupDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          this.workflowCleanupPendingDiagnostics.set(eventIdentity.id, safeLine);
          this.workflowCleanupDiagnosticsSeen.add(eventIdentity.id);
          return true;
        },
      );
      if (accepted > 0) this.workflowCleanupDiagnosticBuffers.delete(identity.id);
      else if (workflowCleanup.line || workflowCleanup.dropping) {
        this.workflowCleanupDiagnosticBuffers.set(identity.id, workflowCleanup);
      } else {
        this.workflowCleanupDiagnosticBuffers.delete(identity.id);
      }
    }
    if (identity.id.startsWith("candidate:anonymous-public-routes@")
      && !this.adminDenialDiagnosticsSeen.has(identity.id)) {
      const adminDenial = this.adminDenialDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        adminDenial,
        text,
        identity,
        ADMIN_DENIAL_DIAGNOSTIC_LIMIT,
        ADMIN_DENIAL_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeAdminDenialDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          this.adminDenialPendingDiagnostics.set(eventIdentity.id, safeLine);
          this.adminDenialDiagnosticsSeen.add(eventIdentity.id);
          return true;
        },
      );
      if (accepted > 0) this.adminDenialDiagnosticBuffers.delete(identity.id);
      else if (adminDenial.line || adminDenial.dropping) {
        this.adminDenialDiagnosticBuffers.set(identity.id, adminDenial);
      } else {
        this.adminDenialDiagnosticBuffers.delete(identity.id);
      }
    }
    const lifecycleCount = this.lifecycleDiagnosticCounts.get(identity.id) ?? 0;
    if (lifecycleCount < LIFECYCLE_DIAGNOSTIC_LIMIT) {
      const lifecycleState = this.lifecycleDiagnosticBuffers.get(identity.id) ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeLifecycleDiagnosticLines(
        lifecycleState,
        text,
        identity,
        LIFECYCLE_DIAGNOSTIC_LIMIT - lifecycleCount,
      );
      if (accepted > 0) this.lifecycleDiagnosticCounts.set(identity.id, lifecycleCount + accepted);
      if (lifecycleState.line || lifecycleState.dropping) {
        this.lifecycleDiagnosticBuffers.set(identity.id, lifecycleState);
      } else {
        this.lifecycleDiagnosticBuffers.delete(identity.id);
      }
    }
    const rscDrainCount = this.rscDrainDiagnosticCounts.get(identity.id) ?? 0;
    if (rscDrainCount < RSC_DRAIN_DIAGNOSTIC_LIMIT) {
      const rscDrainState = this.rscDrainDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        rscDrainState,
        text,
        identity,
        RSC_DRAIN_DIAGNOSTIC_LIMIT - rscDrainCount,
        RSC_DRAIN_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeRscDrainDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          const pending = this.rscDrainPendingDiagnostics.get(eventIdentity.id) ?? [];
          pending.push(safeLine);
          this.rscDrainPendingDiagnostics.set(eventIdentity.id, pending);
          return true;
        },
      );
      if (accepted > 0) this.rscDrainDiagnosticCounts.set(identity.id, rscDrainCount + accepted);
      if (rscDrainState.line || rscDrainState.dropping) {
        this.rscDrainDiagnosticBuffers.set(identity.id, rscDrainState);
      } else {
        this.rscDrainDiagnosticBuffers.delete(identity.id);
      }
    }
    const requestFailureCount = this.requestFailureDiagnosticCounts.get(identity.id) ?? 0;
    if (requestFailureCount < REQUEST_FAILURE_DIAGNOSTIC_LIMIT) {
      const requestFailureState = this.requestFailureDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        requestFailureState,
        text,
        identity,
        REQUEST_FAILURE_DIAGNOSTIC_LIMIT - requestFailureCount,
        REQUEST_FAILURE_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeRequestFailureDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          const pending = this.requestFailurePendingDiagnostics.get(eventIdentity.id) ?? [];
          pending.push(safeLine);
          this.requestFailurePendingDiagnostics.set(eventIdentity.id, pending);
          return true;
        },
      );
      if (accepted > 0) {
        this.requestFailureDiagnosticCounts.set(identity.id, requestFailureCount + accepted);
      }
      if (requestFailureState.line || requestFailureState.dropping) {
        this.requestFailureDiagnosticBuffers.set(identity.id, requestFailureState);
      } else {
        this.requestFailureDiagnosticBuffers.delete(identity.id);
      }
    }
    const tournamentListRscFailureCount = this.tournamentListRscFailureDiagnosticCounts.get(identity.id) ?? 0;
    if (tournamentListRscFailureCount < TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_LIMIT) {
      const state = this.tournamentListRscFailureDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const pending = this.tournamentListRscFailurePendingDiagnostics.get(identity.id) ?? [];
      const accepted = consumeBoundedDiagnosticLines(
        state,
        text,
        identity,
        TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_LIMIT - tournamentListRscFailureCount,
        TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_MAX_BYTES,
        (line, eventIdentity) => {
          const safeLine = safeTournamentListRscFailureDiagnostic(line, eventIdentity);
          if (!safeLine) return false;
          pending.push(safeLine);
          this.tournamentListRscFailurePendingDiagnostics.set(eventIdentity.id, pending);
          return true;
        },
      );
      if (accepted > 0) {
        this.tournamentListRscFailureDiagnosticCounts.set(identity.id, tournamentListRscFailureCount + accepted);
      }
      if (state.line || state.dropping) {
        this.tournamentListRscFailureDiagnosticBuffers.set(identity.id, state);
      } else {
        this.tournamentListRscFailureDiagnosticBuffers.delete(identity.id);
      }
    }
    const profileSelectionCount = this.profileSelectionDiagnosticCounts.get(identity.id) ?? 0;
    if (profileSelectionCount < PROFILE_SELECTION_DIAGNOSTIC_LIMIT) {
      const profileSelectionState = this.profileSelectionDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        profileSelectionState,
        text,
        identity,
        PROFILE_SELECTION_DIAGNOSTIC_LIMIT - profileSelectionCount,
        PROFILE_SELECTION_DIAGNOSTIC_MAX_BYTES,
        writeProfileSelectionDiagnostic,
      );
      if (accepted > 0) {
        this.profileSelectionDiagnosticCounts.set(identity.id, profileSelectionCount + accepted);
      }
      if (profileSelectionState.line || profileSelectionState.dropping) {
        this.profileSelectionDiagnosticBuffers.set(identity.id, profileSelectionState);
      } else {
        this.profileSelectionDiagnosticBuffers.delete(identity.id);
      }
    }
    const apiStatusCount = this.apiStatusDiagnosticCounts.get(identity.id) ?? 0;
    if (apiStatusCount < API_STATUS_DIAGNOSTIC_LIMIT) {
      const apiStatusState = this.apiStatusDiagnosticBuffers.get(identity.id)
        ?? { line: "", bytes: 0, dropping: false };
      const accepted = consumeBoundedDiagnosticLines(
        apiStatusState,
        text,
        identity,
        API_STATUS_DIAGNOSTIC_LIMIT - apiStatusCount,
        API_STATUS_DIAGNOSTIC_MAX_BYTES,
        writeApiStatusDiagnostic,
      );
      if (accepted > 0) this.apiStatusDiagnosticCounts.set(identity.id, apiStatusCount + accepted);
      if (apiStatusState.line || apiStatusState.dropping) {
        this.apiStatusDiagnosticBuffers.set(identity.id, apiStatusState);
      } else {
        this.apiStatusDiagnosticBuffers.delete(identity.id);
      }
    }
  }

  onTestEnd(test, result) {
    const projectName = test.parent?.project?.()?.name ?? "unknown";
    const title = `${test.title}@${projectName}`;
    this.authDiagnosticBuffers.delete(title);
    this.imageDiagnosticBuffers.delete(title);
    this.lifecycleDiagnosticBuffers.delete(title);
    this.rscDrainDiagnosticBuffers.delete(title);
    this.rscDrainDiagnosticCounts.delete(title);
    this.tournamentListRscFailureDiagnosticBuffers.delete(title);
    this.tournamentListRscFailureDiagnosticCounts.delete(title);
    this.requestFailureDiagnosticBuffers.delete(title);
    this.requestFailureDiagnosticCounts.delete(title);
    this.profileSelectionDiagnosticBuffers.delete(title);
    this.apiStatusDiagnosticBuffers.delete(title);
    const outcome = result.status;
    const requestFailureDiagnostic = this.requestFailurePendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && requestFailureDiagnostic) {
      process.stdout.write(requestFailureDiagnostic.join(""));
    }
    this.requestFailurePendingDiagnostics.delete(title);
    const rscDrainDiagnostics = this.rscDrainPendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && rscDrainDiagnostics) {
      process.stdout.write(rscDrainDiagnostics.join(""));
    }
    this.rscDrainPendingDiagnostics.delete(title);
    const tournamentListRscFailureDiagnostics = this.tournamentListRscFailurePendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && tournamentListRscFailureDiagnostics) {
      process.stdout.write(tournamentListRscFailureDiagnostics.join(""));
    }
    this.tournamentListRscFailurePendingDiagnostics.delete(title);
    const workflowCheckpointDiagnostic = this.workflowCheckpointPendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && workflowCheckpointDiagnostic) {
      process.stdout.write(workflowCheckpointDiagnostic);
    }
    this.workflowCheckpointDiagnosticBuffers.delete(title);
    this.workflowCheckpointPendingDiagnostics.delete(title);
    const workflowCleanupDiagnostic = this.workflowCleanupPendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && workflowCleanupDiagnostic) process.stdout.write(workflowCleanupDiagnostic);
    this.workflowCleanupDiagnosticBuffers.delete(title);
    this.workflowCleanupPendingDiagnostics.delete(title);
    const adminDenialDiagnostic = this.adminDenialPendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && adminDenialDiagnostic) process.stdout.write(adminDenialDiagnostic);
    this.adminDenialDiagnosticBuffers.delete(title);
    this.adminDenialPendingDiagnostics.delete(title);
    const pageImageStateDiagnostic = this.pageImageStatePendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && pageImageStateDiagnostic) {
      process.stdout.write(pageImageStateDiagnostic.join(""));
    }
    this.pageImageStateDiagnosticBuffers.delete(title);
    this.pageImageStatePendingDiagnostics.delete(title);
    const policyStateDiagnostic = this.policyStatePendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && policyStateDiagnostic) {
      process.stdout.write(policyStateDiagnostic.join(""));
    }
    this.policyStateDiagnosticBuffers.delete(title);
    this.policyStatePendingDiagnostics.delete(title);
    this.policyStateDiagnosticCounts.delete(title);
    const cspDiagnostic = this.cspPendingDiagnostics.get(title);
    if (FAILURE_STATUSES.has(outcome) && cspDiagnostic) process.stdout.write(cspDiagnostic);
    this.cspProbeDiagnosticBuffers.delete(title);
    this.cspPendingDiagnostics.delete(title);
    const previous = this.tests.get(title);
    const diagnostic = outcome === "passed" && result.retry > 0 && previous
      ? previous.diagnostic
      : failureDetails(result, this.candidateSourceFile);
    this.tests.set(title, {
      outcome,
      expected: test.expectedStatus ?? result.expectedStatus ?? "unknown",
      caseOutcome: caseOutcome(test),
      retry: result.retry,
      diagnostic,
    });
  }

  async onEnd(result) {
    const outcomes = [...this.tests.entries()];
    const unexpectedTestIds = outcomes.some(([id]) => !REQUIRED.includes(id));
    const titleDigest = crypto.createHash("sha256")
      .update(JSON.stringify(outcomes.map(([id]) => id).sort()))
      .digest("hex");
    const counts = {
      total: outcomes.length,
      passed: outcomes.filter(([, value]) => isPassed(value)).length,
      failed: outcomes.filter(([, value]) => ["failed", "timedOut", "interrupted"].includes(value.outcome)
        || (value.outcome === "passed" && (value.expected !== "passed" || value.caseOutcome !== "expected")
          && value.caseOutcome !== "flaky")
        || value.caseOutcome === "unexpected").length,
      skipped: outcomes.filter(([, value]) => value.outcome === "skipped").length,
      flaky: outcomes.filter(([, value]) => value.outcome === "passed"
        && (value.retry > 0 || value.caseOutcome === "flaky")).length,
    };
    for (const id of REQUIRED) {
      const value = this.tests.get(id);
      if (!value) {
        process.stdout.write(
          `candidate-qa-failure: journey=${id} stage=test_discovery family=config`
          + " status=missing error_count=0 error_count_truncated=false error_class=unavailable reason=no_error_detail\n",
        );
      } else if (!isPassed(value)) {
        const detail = value.outcome === "skipped"
          ? { ...value.diagnostic, stage: "test_discovery", family: "config" }
          : value.diagnostic;
        const source = detail.source ? ` source=${detail.source}` : "";
        const launchReason = detail.launchReason ? ` launch_reason=${detail.launchReason}` : "";
        process.stdout.write(
          `candidate-qa-failure: journey=${id} stage=${detail.stage} family=${detail.family}${source}${launchReason}`
          + ` status=${detail.status} error_count=${detail.errorCount}`
          + ` error_count_truncated=${detail.errorCountTruncated}`
          + ` error_class=${detail.errorClass} reason=${detail.reason}\n`,
        );
      }
    }
    const complete = REQUIRED.length === this.tests.size
      && REQUIRED.every((id) => this.tests.has(id))
      && counts.total === REQUIRED.length
      && counts.passed === REQUIRED.length
      && counts.failed === 0
      && counts.skipped === 0
      && counts.flaky === 0
      && result?.status === "passed";
    const report = {
      schema_version: 1,
      status: complete ? "passed" : "failed",
      source_sha: this.sourceSha,
      release_slug: this.releaseSlug,
      run_id: this.runId,
      public_fixture_manifest_sha256: this.publicFixtureManifestSha256,
      public_source_id: this.publicSourceId,
      test_counts: counts,
      test_identity_sha256: titleDigest,
      journeys: REQUIRED,
      cleanup_receipt_sha256: null,
    };
    fs.mkdirSync(path.dirname(this.outputFile), { recursive: true, mode: 0o700 });
    const temporary = `${this.outputFile}.${process.pid}.tmp`;
    fs.writeFileSync(temporary, `${JSON.stringify(report)}\n`, { mode: 0o600, flag: "wx" });
    fs.renameSync(temporary, this.outputFile);
    try { fs.chmodSync(this.outputFile, 0o600); } catch { /* create mode is already private */ }
    process.stdout.write(`candidate-qa: ${report.status.toUpperCase()} total=${counts.total} passed=${counts.passed} failed=${counts.failed} skipped=${counts.skipped} flaky=${counts.flaky} unexpected_test_ids=${unexpectedTestIds}\n`);
    this.cspProbeDiagnosticBuffers.clear();
    this.cspPendingDiagnostics.clear();
    this.policyStateDiagnosticBuffers.clear();
    this.policyStatePendingDiagnostics.clear();
    this.policyStateDiagnosticCounts.clear();
    this.rscDrainDiagnosticBuffers.clear();
    this.rscDrainDiagnosticCounts.clear();
    this.rscDrainPendingDiagnostics.clear();
    this.tournamentListRscFailureDiagnosticBuffers.clear();
    this.tournamentListRscFailureDiagnosticCounts.clear();
    this.tournamentListRscFailurePendingDiagnostics.clear();
    this.workflowCheckpointDiagnosticBuffers.clear();
    this.workflowCheckpointPendingDiagnostics.clear();
    this.workflowCleanupDiagnosticBuffers.clear();
    this.workflowCleanupPendingDiagnostics.clear();
    this.requestFailurePendingDiagnostics.clear();
    this.adminDenialDiagnosticBuffers.clear();
    this.adminDenialPendingDiagnostics.clear();
    this.pageImageStateDiagnosticBuffers.clear();
    this.pageImageStatePendingDiagnostics.clear();
  }
}

CandidateQaReporter.settleCandidateLifecycle = settleCandidateLifecycle;
CandidateQaReporter.createCandidateRequestCancellationTracker = createCandidateRequestCancellationTracker;
CandidateQaReporter.waitForCandidateInviteFlight = waitForCandidateInviteFlight;
CandidateQaReporter.isApprovedSameOriginBundledGameAssetRedirect = isApprovedSameOriginBundledGameAssetRedirect;
module.exports = CandidateQaReporter;
