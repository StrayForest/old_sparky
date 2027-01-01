import { expect, request, test } from "@playwright/test";
import type {
  APIRequestContext,
  Browser,
  BrowserContext,
  BrowserContextOptions,
  Locator,
  Page,
  Request,
  Response,
  TestInfo,
} from "@playwright/test";
import type { PlatformPatchDetail, PlatformPatchSection } from "../../lib/platform-types";
import { formatPatchDate, formatPatchTitle } from "../../lib/patch-format";
import { DEADLOCK_RANK_ASSET_VERSION } from "../../lib/deadlock";
import { expectRenderedPatchChangeList, patchAcceptanceIssues } from "../support/patch-acceptance";
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const origin = requiredEnv("PLATFORM_CANDIDATE_ORIGIN");
const sourceSha = requiredEnv("PLATFORM_CANDIDATE_SOURCE_SHA");
const patchCandidate = { role: requiredEnv("PLATFORM_CANDIDATE_ROLE"), sourceSha };
// The current harness also drives the authenticated predecessor's immutable UI.
const usesLegacyTournamentUI = patchCandidate.role === "baseline"
  && sourceSha === "84406881905e3cf8d44577439d4708ae8e348065";
// The authenticated runner sets this legacy flag only for the exact baseline.
const usesLegacyBaselineCsp = sourceSha === "313b4f702248f8d320fb0f47cb156c45ff048826"
  && process.env.PLATFORM_CANDIDATE_ROLE === "baseline"
  && process.env.PLATFORM_ADSENSE_ENABLED === "false";
const archiveSha256 = requiredEnv("PLATFORM_CANDIDATE_ARCHIVE_SHA256");
const marker = requiredEnv("PLATFORM_CANDIDATE_RUN_ID");
const sessionPath = requiredEnv("PLATFORM_CANDIDATE_SESSION_FILE");
const releaseRoot = requiredEnv("PLATFORM_CANDIDATE_ROOT");
const publicFixtureDir = requiredEnv("PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR");
const publicManifestFile = requiredEnv("PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST");
const identityFile = path.join(releaseRoot, "RELEASE.json");
const candidateCspProbeImageUrl = "https://candidate-csp-probe.invalid/pixel.png";
const candidateCspProbeFetchUrl = "https://candidate-csp-probe.invalid/connect";
const candidateCspProbeOrigin = "https://candidate-csp-probe.invalid";
const candidateCspProbeDocumentPath = "/__candidate-csp-probe";

function tournamentIdentity(testInfo: TestInfo, kind: "public" | "user"): { name: string; description: string } {
  const compactIdentity = createHash("sha256")
    .update(`${marker}\0${kind}${kind === "public" ? "" : `\0${testInfo.project.name}`}`)
    .digest("hex")
    .slice(0, 21);
  return {
    name: `CQA-${compactIdentity}`,
    description: kind === "public"
      ? `Candidate acceptance marker ${marker} public`
      : `Candidate acceptance marker ${marker} ${kind} ${testInfo.project.name}`,
  };
}

type SessionFixture = {
  schema_version: 2;
  marker: string;
  source_sha: string;
  cookie_name: string;
  created_at: string;
  expires_at: string;
  sessions_by_project: Record<string, { organizer: string; player: string; roster: string[] }>;
};
type CandidateRequestEngine = "chromium" | "webkit";
type CandidateRequestCancellationTracker = {
  requestStarted: (
    pageKey: object,
    requestKey: object,
    request: {
      url: string;
      isNavigation: boolean;
      method: string;
      resourceType: string;
      rscHeader: string | null;
      prefetchTier: string | null;
      hasSegmentPrefetch: boolean;
      hasStateTree: boolean;
    },
  ) => boolean;
  requestFinished: (requestKey: object) => boolean;
  failureOwnership: (requestKey: object) => CandidateRequestOwnership;
  beginOwnedAction: (pageKey: object, action: "navigation" | "page_close") => object;
  endOwnedAction: (scope: object) => boolean;
  clearContext: () => void;
  isRecognizedCancellation: (engine: CandidateRequestEngine, errorText: string | null | undefined) => boolean;
  isExpectedCancellation: (
    requestKey: object,
    engine: CandidateRequestEngine,
    errorText: string | null | undefined,
  ) => boolean;
};

type RequestEvidence = {
  contextClosed: boolean;
  externalOrigins: Set<string>;
  blockedExternalRequests: WeakSet<Request>;
  failedLocalRequests: Set<string>;
  pendingPageImageRequests: Map<Page, Set<Request>>;
  requestedPageImageUrls: Map<Page, Set<string>>;
  pageByImageRequest: WeakMap<Request, Page>;
  pageImageRequestMetadata: WeakMap<Request, CandidatePageImageRequestMetadata>;
  activePageImageNavigation: WeakMap<Page, CandidatePageImageNavigation>;
  pageImageFailures: Map<Page, Map<CandidatePublicNavigationCheckpoint, CandidatePageImageFailure[]>>;
  pageImageFailureCounts: Map<Page, Map<CandidatePublicNavigationCheckpoint, number>>;
  pageImageFailuresTruncated: Map<Page, Set<CandidatePublicNavigationCheckpoint>>;
  activeDeparturesByPage: WeakMap<Page, CandidatePageDepartureDiagnosticContext>;
  activeDepartureScopes: Set<CandidatePageDepartureDiagnosticContext>;
  requestDiagnosticMetadata: WeakMap<Request, CandidateRequestDiagnosticMetadata>;
  responseHeadersByRequest: WeakSet<Request>;
  inFlightRequestsByPage: Map<Page, Set<Request>>;
  rscRequestLedgerOverflowByPage: Set<Page>;
  requestLedgerWaitersByPage: Map<Page, Set<() => void>>;
  activeRscDrainByPage: WeakMap<Page, CandidateRscDrainObservation>;
  nextDepartureId: number;
  cspProbeRoutes: Record<CandidateCspProbeKind, CandidateCspProbeRouteCounts>;
  policyRequestFailureCount: number;
  policyRequestFailures: Map<string, CandidateRequestFailureGroup>;
  policyRequestFailuresTruncated: boolean;
  tournamentListRscFailureCount: number;
  tournamentListRscFailureEventCount: number;
  tournamentListRscExpectedCancellationCount: number;
  tournamentListRscCapturedDrainFailureCount: number;
  tournamentListRscOutsideDrainFailureCount: number;
  firstTournamentListRscFailure?: {
    started: CandidateTournamentLinkPhase;
    failed: CandidateTournamentLinkPhase;
    flight: "prefetch_marked" | "unmarked_tree" | "other_rsc" | "unavailable";
  };
  tournamentListRscFailuresTruncated: boolean;
  tournamentListRscFailureDiagnosticEmitted: boolean;
  requestFailureDiagnosticEmitted: boolean;
  requestCancellationTracker: CandidateRequestCancellationTracker;
  engine: CandidateRequestEngine;
  project: string;
  journey: string;
  pageErrors: number;
  consoleErrors: number;
  cspViolations: number;
  pageErrorGroups: Map<CandidatePolicyPageErrorClass, number>;
  pageErrorDetailGroups: Map<string, CandidatePolicyPageErrorDetail>;
  pageErrorFailureDetail: CandidatePolicyPageErrorFailureDetail | null;
  pageErrorLocations: WeakMap<Error, CandidatePolicyPageErrorLocation>;
  consoleErrorGroups: Map<string, CandidatePolicyConsoleEntry>;
  pageErrorsTruncated: boolean;
  consoleErrorsTruncated: boolean;
  browserNon2xxResponses: CandidateBrowserNon2xxResponse[];
  browserNon2xxResponsesTruncated: boolean;
  policyStateDiagnosticEmitted: boolean;
  pageErrorRequests: CandidatePageErrorRequest[];
  pageErrorRequestsByRequest: WeakMap<Request, CandidatePageErrorRequest>;
  pageErrorRequestsTruncated: boolean;
  nextPageErrorRequestOrdinal: number;
};
type CandidateLifecyclePhase = "session_context_init" | "user_workflow_cleanup";
type CandidateLifecycleFailures = {
  logout_failure_count: number;
  policy_failure_count: number;
  close_failure_count: number;
};
type CandidateInviteFlightFailure =
  | "headers_timeout"
  | "request_failed_before_headers"
  | "request_failed_after_headers"
  | "http_non_200"
  | "finish_non_null"
  | "finish_rejected"
  | "finish_timeout"
  | "cancelled";
type CandidateInviteFlightOutcome = "completed" | CandidateInviteFlightFailure;

/* eslint @typescript-eslint/no-require-imports: "off" -- shared with the CommonJS reporter contract. */
const candidateLifecycle = require("./candidate-qa-reporter.cjs") as {
  settleCandidateLifecycle: (
    contexts: BrowserContext[],
    logout: (context: BrowserContext) => Promise<void>,
    assertPolicy: (context: BrowserContext) => Promise<void>,
    primaryFailurePresent: boolean,
    onFailure: (failures: CandidateLifecycleFailures) => void,
  ) => Promise<CandidateLifecycleFailures>;
};
const candidateRequestCancellation = require("./candidate-qa-reporter.cjs") as {
  createCandidateRequestCancellationTracker: (requestOrigin: string) => CandidateRequestCancellationTracker;
};
const candidateInviteFlight = require("./candidate-qa-reporter.cjs") as {
  waitForCandidateInviteFlight: (
    page: Page,
    expected: { origin: string; pathname: string; inviteCode: string },
  ) => { promise: Promise<CandidateInviteFlightOutcome>; cancel: () => CandidateInviteFlightOutcome };
};
const candidateAdminDenial = require("./candidate-qa-reporter.cjs") as {
  isApprovedSameOriginBundledGameAssetRedirect: (input: {
    routeKey: CandidateBrowserResponseRoute;
    sourceUrl: string;
    location: string | null;
    rankAssetVersion: string;
    requestOrigin: string;
    method: string;
    resourceType: string;
    isNavigation: boolean;
    status: number | "invalid";
    redirectedFrom: boolean;
  }) => boolean;
};

type CspEvidence = { effectiveDirective: string; disposition: string; blockedURI: string };

type PublicFixtureManifest = {
  schema_version: 1;
  kind: "platform-candidate-public-patch-fixture";
  expected_source_sha: string;
  run_id: string;
  source_id: string;
  patch_index_sha256: string;
  patch_details: Array<{ id: string; path: string; sha256: string }>;
  image_probes: Array<{ url: string; path: string; sha256: string; content_type: "image/png"; byte_length: number }>;
  payload_tree_sha256: string;
};

type PublicPatch = PlatformPatchDetail & { title: string; published_at: string; url: string; content: string };

type CandidatePublicTournamentRecord = {
  slug: string;
  name: string;
  description?: string | null;
  visibility: string;
  status: string;
  format_slug: string;
  organizer_user_id: string;
};

type CandidateImageFailure =
  | "none"
  | "not_requested"
  | "blocked_csp"
  | "blocked_cross_origin_policy"
  | "blocked_client"
  | "network"
  | "decode"
  | "other"
  | "unknown"
  | "unavailable";

type CandidateImageMime = "image_png" | "other_image" | "other" | "missing" | "unavailable";

type CandidateImageProbeDiagnostic = {
  index: number;
  request_count: number;
  route_hit_count: number;
  fulfilled: boolean;
  status: number | "invalid" | "unavailable";
  mime: CandidateImageMime;
  failure: CandidateImageFailure;
  csp_allowed: boolean;
  source_match: boolean | "unavailable";
};

type CandidateRequestFailureFamily =
  | "external_origin"
  | "home_page"
  | "auth_api"
  | "content_api"
  | "tournament_api"
  | "profile_api"
  | "other_api"
  | "next_static"
  | "next_runtime"
  | "next_rsc"
  | "public_asset"
  | "document"
  | "local_other";

type CandidateRequestFailureResourceType =
  | "document"
  | "stylesheet"
  | "image"
  | "font"
  | "script"
  | "fetch"
  | "xhr"
  | "media"
  | "other";

type CandidateRequestFailureCode =
  | "aborted"
  | "blocked_csp"
  | "blocked_response_policy"
  | "blocked_client"
  | "dns"
  | "timeout"
  | "connection"
  | "network"
  | "other"
  | "unknown";

type CandidateRequestOwnership =
  | "captured_active"
  | "captured_closed"
  | "started_during_navigation"
  | "started_during_page_close"
  | "outside_action"
  | "navigation"
  | "untracked";

type CandidatePublicNavigationCheckpoint =
  | "home_mobile_navigation"
  | "home_desktop_navigation"
  | "tournament_list_navigation"
  | "tournament_detail_navigation"
  | "bracket_navigation"
  | "home_reset_navigation"
  | "tournament_link_click"
  | "tournament_hard_reload"
  | "admin_navigation";
type CandidatePageImageSourceClass = "hero_asset" | "rank_asset" | "other_public_asset" | "other_local" | "external" | "invalid";
type CandidatePageImageDocumentRelation = "old_document" | "destination_document" | "same_url_ambiguous" | "unknown";
type CandidatePageImageSelection = "current_src" | "not_current_src" | "unavailable";
type CandidatePageImageDecodeState = "decoded" | "zero_dimensions" | "incomplete" | "not_selected" | "unavailable";
type CandidatePageImageNavigation = {
  checkpoint: CandidatePublicNavigationCheckpoint;
  sourceUrl: string | null;
  destinationUrl: string | null;
};
type CandidatePageImageRequestMetadata = {
  page: Page;
  requestUrl: string;
  frameUrl: string | null;
  mainFrame: boolean;
  navigation: CandidatePageImageNavigation | null;
};
type CandidatePageImageFailure = CandidatePageImageRequestMetadata & { ownership: CandidateRequestOwnership };
type CandidatePageImageStateEntry = {
  source_class: CandidatePageImageSourceClass;
  document_relation: CandidatePageImageDocumentRelation;
  current_selection: CandidatePageImageSelection;
  decode_state: CandidatePageImageDecodeState;
  ownership: CandidateRequestOwnership;
  count: number;
};
type CandidatePageImageStateDiagnostic = {
  project: string;
  journey: "candidate:anonymous-public-routes";
  checkpoint: CandidatePublicNavigationCheckpoint;
  failure_count: number;
  truncated: boolean;
  image_states: CandidatePageImageStateEntry[];
};

type CandidateRequestFailureEntry = {
  family: CandidateRequestFailureFamily;
  resource_type: CandidateRequestFailureResourceType;
  is_navigation: boolean;
  failure: CandidateRequestFailureCode;
  count: number;
  ownership: CandidateRequestOwnership;
  method: CandidateRequestMethod;
  departure_checkpoint: CandidateDepartureCheckpoint;
  departure_action: CandidateDepartureAction | "not_applicable" | "unavailable";
  departure_result: CandidateDepartureResult | "not_applicable";
  page_relation: CandidateRequestPageRelation;
  frame_relation: CandidateRequestFrameRelation;
  target_relation: CandidateRequestTargetRelation;
};

type CandidateCspProbeKind = "image" | "fetch";
type CandidateDocumentCspPolicy = "expected" | "missing" | "mismatch" | "unavailable";
type CandidateCspProbeCheckpoint = "document_header" | "negative_probes";
type CandidateCspProbeRouteCounts = { hit_count: number; abort_count: number };
type CandidateCspProbeDiagnosticEvent = {
  directive: "script" | "image" | "connect" | "other";
  disposition: "enforce" | "report" | "other";
  blocked_uri: "inline" | "probe_image" | "probe_fetch" | "other";
};

function buildCandidateCspProbeDocument(nonce: string): string {
  if (!/^[A-Za-z0-9+/_=-]{16,128}$/u.test(nonce)) {
    throw new Error("Candidate CSP probe nonce is invalid.");
  }
  return `<!doctype html><html><head><meta charset="utf-8"></head><body>`
    + `<script nonce="${nonce}">window.__candidateInlineProbe=false;window.__candidateNonceControlExecuted=true;</script>`
    + "<script>window.__candidateInlineProbe=true;</script>"
    + `<script nonce="${nonce}">(function(){const image=new Image();image.src=${JSON.stringify(candidateCspProbeImageUrl)};document.body.appendChild(image);void fetch(${JSON.stringify(candidateCspProbeFetchUrl)}).catch(()=>undefined);})();</script>`
    + "</body></html>";
}

type CandidateApiOperation =
  | "tournament_create"
  | "registration_open"
  | "invite_create"
  | "organizer_join"
  | "invite_claim"
  | "helper_join"
  | "registration_close"
  | "ready_check_start"
  | "ready_check_vote"
  | "ready_check_close"
  | "captain_round_start"
  | "auto_assignment_enqueue"
  | "auto_assignment_poll"
  | "auto_assignment_publish"
  | "auto_assignment_lock"
  | "bracket_summary"
  | "match_schedule"
  | "match_report"
  | "final_tournament_read"
  | "final_bracket_read";

type CandidatePolicyConsoleCategory = "csp" | "resource_http" | "next_rsc_fallback" | "hydration" | "network" | "other";
type CandidatePolicyPageErrorClass = "syntax_error" | "type_error" | "reference_error" | "range_error" | "error" | "other" | "unavailable";
type CandidatePolicyPageErrorName =
  | "error"
  | "type_error"
  | "reference_error"
  | "range_error"
  | "syntax_error"
  | "uri_error"
  | "eval_error"
  | "aggregate_error"
  | "dom_exception"
  | "abort_error"
  | "constraint_error"
  | "data_clone_error"
  | "data_error"
  | "encoding_error"
  | "hierarchy_request_error"
  | "index_size_error"
  | "in_use_attribute_error"
  | "invalid_access_error"
  | "invalid_character_error"
  | "invalid_modification_error"
  | "invalid_node_type_error"
  | "invalid_state_error"
  | "namespace_error"
  | "network_error"
  | "no_modification_allowed_error"
  | "not_allowed_error"
  | "not_found_error"
  | "not_readable_error"
  | "not_supported_error"
  | "operation_error"
  | "quota_exceeded_error"
  | "read_only_error"
  | "security_error"
  | "timeout_error"
  | "transaction_inactive_error"
  | "type_mismatch_error"
  | "unknown_error"
  | "url_mismatch_error"
  | "version_error"
  | "wrong_document_error"
  | "webkit_network_error"
  | "unhandled_rejection"
  | "other"
  | "unavailable";
type CandidatePolicyPageErrorRouteFamily =
  | "home"
  | "tournament_list"
  | "tournament_detail"
  | "bracket"
  | "admin"
  | "patch_detail"
  | "other_local"
  | "external"
  | "unknown"
  | "not_applicable";
type CandidatePolicyPageErrorSourceFamily =
  | "next_static"
  | "next_runtime"
  | "same_origin_other"
  | "external"
  | "inline"
  | "unknown";
type CandidateRequestMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE" | "HEAD" | "OPTIONS" | "other";
type CandidateDepartureCheckpoint = CandidateWorkflowCheckpoint | CandidatePublicNavigationCheckpoint | "none" | "unavailable";
type CandidateDepartureAction = "navigation" | "page_close";
type CandidateDepartureResult = "active" | "completed" | "failed" | "unavailable";
type CandidateRequestPageRelation = "same_page" | "other_page" | "unavailable";
type CandidateRequestFrameRelation = "main_frame" | "subframe" | "unavailable";
type CandidateRequestRouteFamily = Exclude<CandidatePolicyPageErrorRouteFamily, "not_applicable">;
type CandidateRequestTargetRelation =
  | "source_family_match"
  | "target_family_match"
  | "source_and_target_family_match"
  | "other_family"
  | "unknown"
  | "not_applicable";
type CandidatePolicyPageErrorDetail = {
  error_name: CandidatePolicyPageErrorName;
  react_error_code: number | "none";
  navigation_checkpoint: CandidatePublicNavigationCheckpoint | "none";
  route_family: CandidatePolicyPageErrorRouteFamily;
  source_family: CandidatePolicyPageErrorSourceFamily;
  source_asset_sha256: string | "unavailable";
  source_line: number | "unavailable";
  source_column: number | "unavailable";
  count: number;
};
type CandidatePolicyPageErrorLocation = Pick<CandidatePolicyPageErrorDetail, "source_family" | "source_asset_sha256" | "source_line" | "source_column">;
type CandidatePolicyPageErrorFailureDetail = {
  name: string;
  message: string;
  stack: string[];
  capturedAtMs: number;
  page: Page;
  nearbyRequests: CandidatePageErrorRequestCorrelation[];
  nearbyRequestsTruncated: boolean;
};
type CandidatePageErrorRequestOutcome = "pending" | "finished" | "http_error" | "request_failed";
type CandidatePageErrorRequest = {
  request: Request;
  page: Page;
  ordinal: number;
  route: CandidateRequestRouteFamily;
  startedAtMs: number;
  completedAtMs: number | null;
  checkpoint: CandidatePublicNavigationCheckpoint | "none";
  departureAction: CandidateDepartureAction | "none";
  departureResult: CandidateDepartureResult | "none";
  method: CandidateRequestMethod;
  resourceType: CandidateRequestFailureResourceType;
  isNavigation: boolean;
  frameRelation: CandidateRequestFrameRelation;
  rscHeaderPresent: boolean;
  prefetchHeaderPresent: boolean;
  segmentPrefetchHeaderPresent: boolean;
  stateTreeHeaderPresent: boolean;
  outcome: CandidatePageErrorRequestOutcome;
  httpStatus: number | "unavailable";
  failureCode: CandidateRequestFailureCode | "none" | "unavailable";
  ownership: CandidateRequestOwnership | "not_applicable" | "unavailable";
};
type CandidatePageErrorRequestCorrelation = {
  request: CandidatePageErrorRequest;
  ordinal: number;
  pageRelation: CandidateRequestPageRelation;
  ageAtErrorMs: number | "over_30m";
  pendingAtError: boolean;
  outcomeAtError: CandidatePageErrorRequestOutcome;
  errorCheckpoint: CandidatePublicNavigationCheckpoint | "none";
  actionAtError: CandidateDepartureAction | "none";
  departureResultAtError: CandidateDepartureResult | "none";
};
type CandidatePolicyPageErrorRequestDiagnostic = {
  ordinal: number;
  route: CandidateRequestRouteFamily;
  age_at_error_ms: number | "over_30m";
  page_relation: CandidateRequestPageRelation;
  same_origin: true;
  checkpoint: CandidatePublicNavigationCheckpoint | "none";
  checkpoint_at_error: CandidatePublicNavigationCheckpoint | "none";
  departure_action: CandidateDepartureAction | "none";
  departure_result: CandidateDepartureResult | "none";
  action_at_error: CandidateDepartureAction | "none";
  departure_result_at_error: CandidateDepartureResult | "none";
  method: CandidateRequestMethod;
  resource_type: CandidateRequestFailureResourceType;
  is_navigation: boolean;
  frame_relation: CandidateRequestFrameRelation;
  rsc_header_present: boolean;
  prefetch_header_present: boolean;
  segment_prefetch_header_present: boolean;
  state_tree_header_present: boolean;
  pending_at_error: boolean;
  outcome_at_error: CandidatePageErrorRequestOutcome;
  outcome: CandidatePageErrorRequestOutcome;
  http_status: number | "unavailable";
  failure_code: CandidateRequestFailureCode | "none" | "unavailable";
  ownership: CandidateRequestOwnership | "not_applicable" | "unavailable";
};
type CandidatePolicyPageErrorFailureDiagnostic = {
  name: string;
  message: string;
  stack: string[];
  nearby_requests: CandidatePolicyPageErrorRequestDiagnostic[];
  nearby_requests_truncated: boolean;
};
type CandidateTournamentLinkPhase = "focus" | "activation" | "destination" | "unavailable";
type CandidatePageDepartureDiagnosticContext = {
  id: number;
  page: Page;
  action: CandidateDepartureAction;
  checkpoint: CandidateDepartureCheckpoint;
  sourceFamily: CandidateRequestRouteFamily;
  destinationFamily: CandidateRequestRouteFamily;
  result: CandidateDepartureResult;
  tournamentLinkPhase?: CandidateTournamentLinkPhase;
};
type CandidateRequestDiagnosticMetadata = {
  requestPage: Page | null;
  tournamentLinkStart?: CandidateTournamentLinkPhase;
  method: CandidateRequestMethod;
  pageRelation: CandidateRequestPageRelation;
  frameRelation: CandidateRequestFrameRelation;
  targetFamily: CandidateRequestRouteFamily;
  sameOriginRscFetch: boolean;
  prefetchHint: boolean;
  departure: CandidatePageDepartureDiagnosticContext | null;
};
type CandidateRscDrainCheckpoint =
  | "tournament_list_navigation"
  | "tournament_detail_navigation"
  | "home_reset_navigation"
  | "tournament_hard_reload"
  | "public_content_detail_navigation";
type CandidateRscDrainObservation = {
  observedRequests: Set<Request>;
  pendingSnapshotRequests: WeakSet<Request>;
  readinessFramesActive: boolean;
  rscRequestStartedDuringReadinessFrame: boolean;
  initialPendingCount: number;
  terminalCount: number;
  requestFailureCount: number;
};
type CandidateRequestFailureGroup = {
  entry: CandidateRequestFailureEntry;
  diagnostic: CandidateRequestDiagnosticMetadata;
};
type CandidatePolicyConsoleEntry = {
  category: CandidatePolicyConsoleCategory;
  family: CandidateRequestFailureFamily | "unavailable";
  http_status: number | "unavailable";
  count: number;
};
type CandidateBrowserResponseRoute =
  | "admin_page"
  | "public_page"
  | "api"
  | "hero_image_api"
  | "rank_image_api"
  | "asset"
  | "next_static"
  | "next_runtime"
  | "local_other"
  | "external"
  | "invalid";
type CandidateBrowserNon2xxResponse = {
  page: Page | null;
  response: Response;
  route_key: CandidateBrowserResponseRoute;
  status: number | "invalid";
  resource_type: CandidateRequestFailureResourceType;
  method: string;
  is_navigation: boolean;
  same_origin_bundle_target: boolean;
};
type CandidateWorkflowCheckpoint =
  | "setup_sessions"
  | "setup_contexts"
  | "cover_upload"
  | "profile_edit"
  | "profile_save"
  | "tournament_create"
  | "registration"
  | "registration_ui"
  | "ready_check"
  | "assignment"
  | "player_clock_install"
  | "bracket_player_page_create"
  | "bracket_player_navigation"
  | "bracket_player_shell"
  | "bracket_organizer_page_create"
  | "bracket_organizer_navigation"
  | "bracket_organizer_shell"
  | "bracket_summary"
  | "bracket_match_lookup"
  | "match_schedule"
  | "match_schedule_clock"
  | "match_schedule_no_refetch_check"
  | "bracket_player_reload"
  | "bracket_schedule_display"
  | "bracket_organizer_reload"
  | "bracket_match_card_lookup"
  | "bracket_score_focus"
  | "bracket_home_score_fill"
  | "bracket_away_score_fill"
  | "bracket_score_ready"
  | "match_report_click"
  | "match_report"
  | "match_report_response"
  | "match_report_ui"
  | "final_state";
type CandidateWorkflowApiStage = "none" | "csrf" | "request" | "status" | "json";
type CandidateWorkflowErrorClass = "timeout" | "assertion" | "type_error" | "reference_error" | "range_error" | "error" | "other" | "unavailable";
type CandidateWorkflowCleanupRole = "organizer" | "player" | "roster";
type CandidateWorkflowCleanupStage = "csrf" | "logout_request" | "logout_status" | "session_check_request" | "session_check_status";
type CandidateWorkflowCleanupErrorClass = "timeout" | "type_error" | "reference_error" | "range_error" | "error" | "other" | "unavailable";
type CandidateWorkflowCleanupFailure = {
  role: CandidateWorkflowCleanupRole;
  stage: CandidateWorkflowCleanupStage;
  expected_status: number;
  actual_status: number | "unavailable";
  error_class: CandidateWorkflowCleanupErrorClass;
};
type CandidateWorkflowCleanupTrace = {
  stage: CandidateWorkflowCleanupStage;
  expected_status: number;
  actual_status: number | "unavailable";
};
type CandidateWorkflowApiTrace = {
  operation: CandidateApiOperation | "none";
  stage: CandidateWorkflowApiStage;
  expectedStatus: number | "unavailable";
  actualStatus: number | "unavailable";
  inviteFlightFailure?: CandidateInviteFlightFailure;
};

type CandidateProfileDiagnosticValue = number | "unavailable";
type CandidateProfileMembership = [boolean, boolean, boolean] | "unavailable";
type CandidateProfileLocatorCounts = [number, number, number] | "unavailable";
type CandidateProfileSelectedFlags = [boolean | "unavailable", boolean | "unavailable", boolean | "unavailable"];

type CandidateRequestFailureDiagnostic = {
  project: string;
  journey: string;
  checkpoint: "policy_requests";
  failure_count: number;
  failures: CandidateRequestFailureEntry[];
  truncated: boolean;
};

type CandidateApiStatusDiagnostic = {
  project: "desktop-chromium";
  journey: "candidate:user-workflow";
  operation: CandidateApiOperation;
  expected_status: number;
  actual_status: number;
};

type CandidatePolicyStateDiagnostic = {
  project: string;
  journey: string;
  checkpoint: "assert_policy";
  external_origin_count: number;
  failed_local_count: number;
  page_error_count: number;
  console_error_count: number;
  csp_violation_count: number;
  console_truncated: boolean;
  console_errors: CandidatePolicyConsoleEntry[];
  page_truncated: boolean;
  page_errors: Array<{ error_class: CandidatePolicyPageErrorClass; count: number }>;
  page_error_details: CandidatePolicyPageErrorDetail[];
  page_error_failure: CandidatePolicyPageErrorFailureDiagnostic | null;
};

type CandidateWorkflowCheckpointDiagnostic = {
  project: "desktop-chromium";
  journey: "candidate:user-workflow";
  checkpoint: CandidateWorkflowCheckpoint;
  api_operation: CandidateApiOperation | "none";
  api_stage: CandidateWorkflowApiStage;
  expected_status: number | "unavailable";
  actual_status: number | "unavailable";
  error_class: CandidateWorkflowErrorClass;
  invite_flight?: CandidateInviteFlightFailure;
};

type CandidateAdminDenialResponseEntry = {
  route_key: CandidateBrowserResponseRoute;
  status: number | "invalid";
  resource_type: CandidateRequestFailureResourceType;
  is_navigation: boolean;
  same_origin_bundle_target: boolean;
  count: number;
};

type CandidateAdminDenialDiagnostic = {
  project: string;
  journey: "candidate:anonymous-public-routes";
  checkpoint: "admin_denial_probe";
  api_status: number | "unavailable" | "invalid";
  browser_status: number | "unavailable" | "invalid";
  browser_route_key: CandidateBrowserResponseRoute | "unavailable";
  browser_resource_type: CandidateRequestFailureResourceType | "unavailable";
  browser_is_main_frame_get: boolean;
  browser_no_redirect: boolean;
  non_2xx_count: number;
  non_2xx_truncated: boolean;
  non_2xx_responses: CandidateAdminDenialResponseEntry[];
  admin_404_count: number;
  console_truncated: boolean;
  console_404_count: number;
  console_other_count: number;
  failed_local_count: number;
  external_origin_count: number;
  page_error_count: number;
  csp_violation_count: number | "unavailable";
};

type CandidateProfileSelectionDiagnostic = {
  project: string;
  journey: "candidate:user-workflow";
  checkpoint: "hero_selection";
  pool_count: CandidateProfileDiagnosticValue;
  pool_membership: CandidateProfileMembership;
  locator_counts: CandidateProfileLocatorCounts;
  selected_flags: CandidateProfileSelectedFlags;
  selected_badge_count: CandidateProfileDiagnosticValue;
};

const evidenceByContext = new WeakMap<BrowserContext, RequestEvidence>();
const workflowApiTraceByContext = new WeakMap<BrowserContext, CandidateWorkflowApiTrace>();
const workflowCleanupRoleByContext = new WeakMap<BrowserContext, CandidateWorkflowCleanupRole>();
const csrfByContext = new WeakMap<BrowserContext, string>();
const sessionUserIdByContext = new WeakMap<BrowserContext, string>();
const candidateProjectNames = new Set(["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"]);
const candidatePublicPolicyStateJourneys = new Set([
  "candidate:artifact-identity",
  "candidate:anonymous-public-routes",
  "candidate:public-content-rendering",
]);
const candidateProfileHeroOrder = ["Abrams", "Apollo", "Bebop"] as const;

function safeHttpStatusBucket(status: number): "1xx" | "2xx" | "3xx" | "4xx" | "5xx" | "other" {
  if (!Number.isSafeInteger(status) || status < 100 || status > 599) return "other";
  return `${Math.floor(status / 100)}xx` as "1xx" | "2xx" | "3xx" | "4xx" | "5xx";
}

function safeHttpStatus(status: number): number | "invalid" {
  return Number.isSafeInteger(status) && status >= 100 && status <= 599 ? status : "invalid";
}

function candidatePolicyPageErrorClass(error: unknown): CandidatePolicyPageErrorClass {
  if (!(error instanceof Error)) return "unavailable";
  switch (error.name.split(":", 1)[0]?.trim()) {
    case "SyntaxError": return "syntax_error";
    case "TypeError": return "type_error";
    case "ReferenceError": return "reference_error";
    case "RangeError": return "range_error";
    case "Error": return "error";
    default: return "other";
  }
}

function candidatePolicyErrorProperty(error: unknown, property: "name" | "message" | "stack", maxLength = 512): string | null {
  if (typeof error !== "object" || error === null) return null;
  try {
    const value = (error as Record<string, unknown>)[property];
    return typeof value === "string" ? value.slice(0, maxLength) : null;
  } catch {
    return null;
  }
}

const candidatePolicyPageErrorFailureNames = new Set([
  "Error", "TypeError", "ReferenceError", "RangeError", "SyntaxError", "URIError", "EvalError", "AggregateError",
  "DOMException", "AbortError", "NetworkError", "SecurityError", "TimeoutError", "WebKitNetworkError",
]);

function candidatePolicyPageErrorFailureName(error: unknown): string {
  const rawName = candidatePolicyErrorProperty(error, "name", 128);
  const normalizedName = rawName?.split(":", 1)[0]?.trim();
  return normalizedName && candidatePolicyPageErrorFailureNames.has(normalizedName) ? normalizedName : "other";
}

function candidatePolicyPageErrorName(error: unknown): CandidatePolicyPageErrorName {
  const name = candidatePolicyErrorProperty(error, "name");
  const normalizedName = name?.split(":", 1)[0]?.trim();
  if (!normalizedName) return "unavailable";
  switch (normalizedName) {
    case "Error": return "error";
    case "TypeError": return "type_error";
    case "ReferenceError": return "reference_error";
    case "RangeError": return "range_error";
    case "SyntaxError": return "syntax_error";
    case "URIError": return "uri_error";
    case "EvalError": return "eval_error";
    case "AggregateError": return "aggregate_error";
    case "DOMException": return "dom_exception";
    case "AbortError": return "abort_error";
    case "ConstraintError": return "constraint_error";
    case "DataCloneError": return "data_clone_error";
    case "DataError": return "data_error";
    case "EncodingError": return "encoding_error";
    case "HierarchyRequestError": return "hierarchy_request_error";
    case "IndexSizeError": return "index_size_error";
    case "InUseAttributeError": return "in_use_attribute_error";
    case "InvalidAccessError": return "invalid_access_error";
    case "InvalidCharacterError": return "invalid_character_error";
    case "InvalidModificationError": return "invalid_modification_error";
    case "InvalidNodeTypeError": return "invalid_node_type_error";
    case "InvalidStateError": return "invalid_state_error";
    case "NamespaceError": return "namespace_error";
    case "NetworkError": return "network_error";
    case "NoModificationAllowedError": return "no_modification_allowed_error";
    case "NotAllowedError": return "not_allowed_error";
    case "NotFoundError": return "not_found_error";
    case "NotReadableError": return "not_readable_error";
    case "NotSupportedError": return "not_supported_error";
    case "OperationError": return "operation_error";
    case "QuotaExceededError": return "quota_exceeded_error";
    case "ReadOnlyError": return "read_only_error";
    case "SecurityError": return "security_error";
    case "TimeoutError": return "timeout_error";
    case "TransactionInactiveError": return "transaction_inactive_error";
    case "TypeMismatchError": return "type_mismatch_error";
    case "UnknownError": return "unknown_error";
    case "URLMismatchError": return "url_mismatch_error";
    case "VersionError": return "version_error";
    case "WrongDocumentError": return "wrong_document_error";
    case "WebKitNetworkError": return "webkit_network_error";
    case "Unhandled Promise Rejection":
    case "UnhandledRejection":
    case "UnhandledPromiseRejection":
    case "UnhandledPromiseRejectionError": return "unhandled_rejection";
    default:
      if (typeof error === "object" && error !== null) {
        try {
          const constructor = (error as { constructor?: { name?: unknown } }).constructor;
          if (constructor?.name === "DOMException") return "dom_exception";
        } catch { /* fall through to the closed name mapping */ }
      }
      return "other";
  }
}

function candidatePolicyReactErrorCode(error: unknown): number | "none" {
  const message = candidatePolicyErrorProperty(error, "message");
  const reactMessage = message?.replace(
    /^(?:Error|TypeError|ReferenceError|RangeError|SyntaxError|URIError|EvalError|AggregateError): /u,
    "",
  );
  const match = reactMessage ? /^Minified React error #([1-9]\d{0,3});/u.exec(reactMessage) : null;
  return match ? Number(match[1]) : "none";
}

function candidatePolicyPageErrorRouteFamily(page: Page): CandidatePolicyPageErrorRouteFamily {
  try {
    return candidatePolicyRouteFamilyFromUrl(page.url());
  } catch {
    return "unknown";
  }
}

function candidatePolicyRouteFamilyFromUrl(rawUrl: string): CandidateRequestRouteFamily {
  if (!rawUrl || rawUrl.length > 4096) return "unknown";
  try {
    const parsedUrl = new URL(rawUrl);
    if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") return "unknown";
    if (parsedUrl.origin !== new URL(origin).origin) return "external";
    const route = parsedUrl.pathname;
    if (route === "/") return "home";
    if (/^\/tournaments\/?$/u.test(route)) return "tournament_list";
    if (/^\/tournaments\/[^/]+\/bracket\/?$/u.test(route)) return "bracket";
    if (/^\/tournaments\/[^/]+\/?$/u.test(route)) return "tournament_detail";
    if (/^\/admin\/?$/u.test(route)) return "admin";
    if (/^\/patches\/[^/]+\/?$/u.test(route)) return "patch_detail";
    return "other_local";
  } catch {
    return "unknown";
  }
}

function candidatePolicyRouteFamilyFromPage(page: Page): CandidateRequestRouteFamily {
  try {
    return candidatePolicyRouteFamilyFromUrl(page.url());
  } catch {
    return "unknown";
  }
}

function candidatePolicyPageErrorSourceFamily(sourceUrl: string): CandidatePolicyPageErrorSourceFamily {
  if (!sourceUrl || sourceUrl.length > 4096) return "unknown";
  if (sourceUrl.startsWith("blob:") || sourceUrl.startsWith("data:")) return "inline";
  if (sourceUrl.startsWith("webpack-internal://") || sourceUrl.startsWith("webpack://")) return "next_runtime";
  try {
    const parsedUrl = new URL(sourceUrl);
    if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") return "unknown";
    if (parsedUrl.origin !== new URL(origin).origin) return "external";
    if (parsedUrl.pathname.startsWith("/_next/static/")) return "next_static";
    if (parsedUrl.pathname.startsWith("/_next/")) return "next_runtime";
    return "same_origin_other";
  } catch {
    return "unknown";
  }
}

function candidatePolicyPageErrorSourceAssetSha256(sourceUrl: string): string | "unavailable" {
  if (!sourceUrl || sourceUrl.length > 4096) return "unavailable";
  try {
    const parsedUrl = new URL(sourceUrl);
    const safePath = /^\/_next\/static\/(?:[A-Za-z0-9._-]+\/)*[A-Za-z0-9._-]+\.m?js$/u.test(parsedUrl.pathname);
    if (parsedUrl.origin !== new URL(origin).origin || parsedUrl.username || parsedUrl.password || !safePath) {
      return "unavailable";
    }
    return createHash("sha256").update(parsedUrl.pathname, "utf8").digest("hex");
  } catch {
    return "unavailable";
  }
}

function candidatePolicyPageErrorLocation(location: { url: string; line: number; column: number }): CandidatePolicyPageErrorLocation {
  const boundedCoordinate = (value: number): number | "unavailable" => (
    Number.isSafeInteger(value) && value >= 0 && value < 10_000_000 ? value + 1 : "unavailable"
  );
  return {
    source_family: candidatePolicyPageErrorSourceFamily(location.url),
    source_asset_sha256: candidatePolicyPageErrorSourceAssetSha256(location.url),
    source_line: boundedCoordinate(location.line),
    source_column: boundedCoordinate(location.column),
  };
}

function candidatePolicyPageErrorStack(error: Error): string[] {
  const rawStack = candidatePolicyErrorProperty(error, "stack", 8192);
  if (!rawStack) return [];
  try {
    const sameOrigin = new URL(origin).origin;
    const framePath = /^(\/_next\/static\/(?:[A-Za-z0-9._-]+\/)*[A-Za-z0-9._-]+\.m?js)(?::([0-9]{1,8}):([0-9]{1,8}))?/u;
    const frames: string[] = [];
    for (const rawFrame of rawStack.split(/\r?\n/u).slice(1, 17)) {
      const originIndex = rawFrame.indexOf(sameOrigin);
      if (originIndex < 0) continue;
      const match = framePath.exec(rawFrame.slice(originIndex + sameOrigin.length));
      if (!match) continue;
      const pathSegments = match[1].slice("/_next/static/".length).split("/");
      if (pathSegments.some((segment) => segment === "." || segment === "..")) continue;
      const normalized = `${match[1]}${match[2] && match[3] ? `:${match[2]}:${match[3]}` : ""}`;
      if (Buffer.byteLength(normalized, "utf8") > 256) continue;
      if (!frames.includes(normalized)) frames.push(normalized);
      if (frames.length >= 4) break;
    }
    return frames;
  } catch {
    return [];
  }
}

function candidatePolicyPageErrorDetailKey(detail: CandidatePolicyPageErrorDetail): string {
  return [
    detail.error_name,
    detail.react_error_code,
    detail.navigation_checkpoint,
    detail.route_family,
    detail.source_family,
    detail.source_asset_sha256,
    detail.source_line,
    detail.source_column,
  ].join(":");
}

function candidatePolicyPageErrorDetail(
  evidence: RequestEvidence,
  page: Page,
  error: unknown,
): CandidatePolicyPageErrorDetail {
  const navigation = evidence.activePageImageNavigation.get(page);
  const errorLocation = error instanceof Error ? evidence.pageErrorLocations.get(error) : undefined;
  return {
    error_name: candidatePolicyPageErrorName(error),
    react_error_code: candidatePolicyReactErrorCode(error),
    navigation_checkpoint: navigation?.checkpoint ?? "none",
    route_family: navigation ? "not_applicable" : candidatePolicyPageErrorRouteFamily(page),
    ...(errorLocation ?? {
      source_family: "unknown" as const,
      source_asset_sha256: "unavailable" as const,
      source_line: "unavailable" as const,
      source_column: "unavailable" as const,
    }),
    count: 1,
  };
}

function candidatePolicyConsoleFailure(text: string): Omit<CandidatePolicyConsoleEntry, "count"> {
  const boundedText = text.slice(0, 4096);
  if (boundedText.includes("Content Security Policy") && boundedText.startsWith("Refused to")) {
    return { category: "csp", family: "unavailable", http_status: "unavailable" };
  }
  const resourceStatus = /^Failed to load resource: the server responded with a status of ([1-5]\d\d)\b/u.exec(boundedText);
  if (resourceStatus) {
    return { category: "resource_http", family: "unavailable", http_status: Number(resourceStatus[1]) };
  }
  if (boundedText.startsWith("Failed to fetch RSC payload")
    && boundedText.includes("Falling back to browser navigation.")) {
    return { category: "next_rsc_fallback", family: "next_rsc", http_status: "unavailable" };
  }
  if (boundedText.startsWith("Hydration failed because the server rendered HTML didn't match the client.")) {
    return { category: "hydration", family: "unavailable", http_status: "unavailable" };
  }
  if (/^Minified React error #(?:418|419|422|423);/u.test(boundedText)) {
    return { category: "hydration", family: "unavailable", http_status: "unavailable" };
  }
  if (/^Failed to load resource: net::ERR_[A-Z0-9_]+(?:\s|$)/u.test(boundedText)) {
    return { category: "network", family: "unavailable", http_status: "unavailable" };
  }
  return { category: "other", family: "unavailable", http_status: "unavailable" };
}

function trackCandidatePageErrorRequest(
  evidence: RequestEvidence,
  page: Page,
  request: Request,
): void {
  if (evidence.journey !== "candidate:anonymous-public-routes") return;
  let requestUrl: URL;
  let requestHeaders: Record<string, string>;
  try {
    requestUrl = new URL(request.url());
    requestHeaders = request.headers();
  } catch { return; }
  if (requestUrl.origin !== origin) return;
  const isRsc = requestHeaders.rsc === "1" || requestUrl.searchParams.has("_rsc");
  let resourceType: CandidateRequestFailureResourceType;
  try { resourceType = candidateRequestResourceType(request); } catch { return; }
  if (!isRsc && resourceType !== "fetch" && resourceType !== "xhr") return;
  const navigation = evidence.activePageImageNavigation.get(page);
  const departure = evidence.activeDeparturesByPage.get(page);
  let frameRelation: CandidateRequestFrameRelation = "unavailable";
  try { frameRelation = request.frame() === page.mainFrame() ? "main_frame" : "subframe"; } catch { /* worker requests have no frame */ }
  const record: CandidatePageErrorRequest = {
    request,
    page,
    ordinal: ++evidence.nextPageErrorRequestOrdinal,
    route: candidatePolicyRouteFamilyFromUrl(request.url()),
    startedAtMs: performance.now(),
    completedAtMs: null,
    checkpoint: navigation?.checkpoint ?? "none",
    departureAction: departure?.action ?? "none",
    departureResult: departure?.result ?? "none",
    method: candidateRequestMethod(request.method()),
    resourceType,
    isNavigation: request.isNavigationRequest(),
    frameRelation,
    rscHeaderPresent: requestHeaders.rsc === "1",
    prefetchHeaderPresent: typeof requestHeaders["next-router-prefetch"] === "string"
      && requestHeaders["next-router-prefetch"].length > 0,
    segmentPrefetchHeaderPresent: typeof requestHeaders["next-router-segment-prefetch"] === "string"
      && requestHeaders["next-router-segment-prefetch"].length > 0,
    stateTreeHeaderPresent: typeof requestHeaders["next-router-state-tree"] === "string"
      && requestHeaders["next-router-state-tree"].length > 0,
    outcome: "pending",
    httpStatus: "unavailable",
    failureCode: "none",
    ownership: "not_applicable",
  };
  if (evidence.pageErrorRequests.length >= 16) {
    const completedIndex = evidence.pageErrorRequests.findIndex((entry) => entry.outcome !== "pending");
    if (completedIndex < 0) {
      evidence.pageErrorRequestsTruncated = true;
      return;
    }
    const [discarded] = evidence.pageErrorRequests.splice(completedIndex, 1);
    evidence.pageErrorRequestsByRequest.delete(discarded.request);
    evidence.pageErrorRequestsTruncated = true;
  }
  evidence.pageErrorRequests.push(record);
  evidence.pageErrorRequestsByRequest.set(request, record);
}

function finishCandidatePageErrorRequest(evidence: RequestEvidence, request: Request): void {
  const record = evidence.pageErrorRequestsByRequest.get(request);
  if (!record) return;
  record.completedAtMs = performance.now();
  if (record.outcome === "pending") record.outcome = "finished";
}

function recordCandidatePageErrorRequestResponse(
  evidence: RequestEvidence,
  request: Request,
  status: number | "invalid",
): void {
  const record = evidence.pageErrorRequestsByRequest.get(request);
  if (!record) return;
  if (typeof status === "number" && status >= 100 && status <= 599) {
    record.httpStatus = status;
    if (status >= 400) record.outcome = "http_error";
  }
}

function recordCandidatePageErrorRequestFailure(
  evidence: RequestEvidence,
  request: Request,
  errorText: string | null | undefined,
  ownership: CandidateRequestOwnership,
): void {
  const record = evidence.pageErrorRequestsByRequest.get(request);
  if (!record) return;
  record.completedAtMs = performance.now();
  record.outcome = "request_failed";
  record.failureCode = candidateRequestFailureCode(errorText, evidence.engine, evidence.requestCancellationTracker);
  record.ownership = ownership;
}

function candidatePageErrorRequestsAtError(
  evidence: RequestEvidence,
  page: Page,
  capturedAtMs: number,
): { requests: CandidatePageErrorRequestCorrelation[]; truncated: boolean } {
  const requests = evidence.pageErrorRequests.filter((request) => (
    request.startedAtMs <= capturedAtMs
    && (request.outcome === "pending"
      || (request.completedAtMs !== null && capturedAtMs - request.completedAtMs <= 10_000))
  )).sort((left, right) => {
    const leftPending = left.outcome === "pending";
    const rightPending = right.outcome === "pending";
    if (leftPending !== rightPending) return leftPending ? -1 : 1;
    const leftSamePage = left.page === page;
    const rightSamePage = right.page === page;
    if (leftSamePage !== rightSamePage) return leftSamePage ? -1 : 1;
    return right.startedAtMs - left.startedAtMs || left.ordinal - right.ordinal;
  });
  const truncated = requests.length > 4;
  return { requests: requests.slice(0, 4).map((request, index) => {
    const currentNavigation = evidence.activePageImageNavigation.get(request.page);
    const currentDeparture = evidence.activeDeparturesByPage.get(request.page);
    const ageAtErrorMs = Math.max(0, Math.round(capturedAtMs - request.startedAtMs));
    return {
      request,
      ordinal: index + 1,
      pageRelation: request.page === page ? "same_page" : "other_page",
      ageAtErrorMs: ageAtErrorMs > 30 * 60 * 1000 ? "over_30m" : ageAtErrorMs,
      pendingAtError: request.outcome === "pending",
      outcomeAtError: request.outcome,
      errorCheckpoint: currentNavigation?.checkpoint ?? "none",
      actionAtError: currentDeparture?.action ?? "none",
      departureResultAtError: currentDeparture?.result ?? "none",
    };
  }), truncated };
}

function recordCandidatePolicyPageError(evidence: RequestEvidence, page: Page, error: unknown): void {
  if (evidence.pageErrors >= 255) {
    evidence.pageErrorsTruncated = true;
    return;
  }
  evidence.pageErrors += 1;
  const errorClass = candidatePolicyPageErrorClass(error);
  const count = evidence.pageErrorGroups.get(errorClass) ?? 0;
  if (count >= 255) {
    evidence.pageErrorsTruncated = true;
  } else if (evidence.pageErrorGroups.has(errorClass)) {
    evidence.pageErrorGroups.set(errorClass, count + 1);
  } else if (evidence.pageErrorGroups.size < 4) {
    evidence.pageErrorGroups.set(errorClass, 1);
  } else {
    evidence.pageErrorsTruncated = true;
  }
  const detail = candidatePolicyPageErrorDetail(evidence, page, error);
  if (
    evidence.pageErrorFailureDetail === null
    && evidence.journey === "candidate:anonymous-public-routes"
    && error instanceof Error
  ) {
    const capturedAtMs = performance.now();
    const nearbyRequests = candidatePageErrorRequestsAtError(evidence, page, capturedAtMs);
    evidence.pageErrorFailureDetail = {
      name: candidatePolicyPageErrorFailureName(error),
      message: candidatePolicyErrorProperty(error, "message", 2048) ?? "unavailable",
      stack: candidatePolicyPageErrorStack(error),
      page,
      capturedAtMs,
      nearbyRequests: nearbyRequests.requests,
      nearbyRequestsTruncated: evidence.pageErrorRequestsTruncated || nearbyRequests.truncated,
    };
  }
  const detailKey = candidatePolicyPageErrorDetailKey(detail);
  const existingDetail = evidence.pageErrorDetailGroups.get(detailKey);
  if (existingDetail) {
    if (existingDetail.count >= 255) {
      evidence.pageErrorsTruncated = true;
    } else {
      existingDetail.count += 1;
    }
  } else if (evidence.pageErrorDetailGroups.size < 4) {
    evidence.pageErrorDetailGroups.set(detailKey, detail);
  } else {
    evidence.pageErrorsTruncated = true;
  }
}

function recordCandidatePolicyConsoleError(evidence: RequestEvidence, text: string): void {
  if (evidence.consoleErrors >= 255) {
    evidence.consoleErrorsTruncated = true;
    return;
  }
  evidence.consoleErrors += 1;
  const failure = candidatePolicyConsoleFailure(text);
  const key = `${failure.category}\0${failure.family}\0${failure.http_status}`;
  const existing = evidence.consoleErrorGroups.get(key);
  if (existing) {
    if (existing.count >= 255) evidence.consoleErrorsTruncated = true;
    else existing.count += 1;
  } else if (evidence.consoleErrorGroups.size < 6) {
    evidence.consoleErrorGroups.set(key, { ...failure, count: 1 });
  } else {
    evidence.consoleErrorsTruncated = true;
  }
}

function candidateRequestFailureFamily(request: Request, pathname: string): CandidateRequestFailureFamily {
  if (pathname.startsWith("/api/v1/auth/")) return "auth_api";
  if (pathname.startsWith("/api/v1/content/")) return "content_api";
  if (pathname.startsWith("/api/v1/tournaments")) return "tournament_api";
  if (pathname.startsWith("/api/v1/profiles/")) return "profile_api";
  if (pathname.startsWith("/api/v1/")) return "other_api";
  if (pathname.startsWith("/_next/static/")) return "next_static";
  if (pathname.startsWith("/_next/")) return "next_runtime";
  if (pathname.startsWith("/assets/")) return "public_asset";
  if (request.headers().rsc === "1") return "next_rsc";
  if (pathname === "/") return "home_page";
  if (request.isNavigationRequest()) return "document";
  return "local_other";
}

function candidateBrowserResponseRoute(request: Request): CandidateBrowserResponseRoute {
  try {
    const url = new URL(request.url());
    if (url.origin !== origin) return "external";
    const pathname = url.pathname;
    if (pathname === "/admin") return "admin_page";
    if (/^\/api\/v1\/content\/game-assets\/heroes\/[^/]+\.png$/u.test(pathname)) return "hero_image_api";
    if (/^\/api\/v1\/content\/game-assets\/ranks\/[^/]+\.webp$/u.test(pathname)) return "rank_image_api";
    if (pathname.startsWith("/api/v1/")) return "api";
    if (pathname.startsWith("/_next/static/")) return "next_static";
    if (pathname.startsWith("/_next/")) return "next_runtime";
    if (
      pathname.startsWith("/assets/")
      || pathname === "/favicon.ico"
      || pathname === "/icon.png"
      || pathname === "/apple-icon.png"
      || pathname === "/manifest"
      || pathname === "/manifest.webmanifest"
    ) return "asset";
    if (
      pathname === "/"
      || pathname === "/tournaments"
      || pathname.startsWith("/tournaments/")
      || pathname.startsWith("/patches/")
      || pathname === "/profile/me"
    ) return "public_page";
    return "local_other";
  } catch {
    return "invalid";
  }
}

function candidateBrowserNon2xxResponseSummary(
  evidence: RequestEvidence,
): { count: number; truncated: boolean; responses: CandidateAdminDenialResponseEntry[] } {
  const grouped = new Map<string, CandidateAdminDenialResponseEntry>();
  let truncated = evidence.browserNon2xxResponsesTruncated;
  for (const record of evidence.browserNon2xxResponses) {
    const key = `${record.route_key}\0${record.status}\0${record.resource_type}\0${record.is_navigation}\0${record.same_origin_bundle_target}`;
    const existing = grouped.get(key);
    if (existing) {
      existing.count = Math.min(255, existing.count + 1);
    } else if (grouped.size < 8) {
      grouped.set(key, {
        route_key: record.route_key,
        status: record.status,
        resource_type: record.resource_type,
        is_navigation: record.is_navigation,
        same_origin_bundle_target: record.same_origin_bundle_target,
        count: 1,
      });
    } else {
      truncated = true;
    }
  }
  const responses = [...grouped.values()].sort((left, right) => (
    `${left.route_key}\0${left.status}\0${left.resource_type}\0${left.is_navigation}\0${left.same_origin_bundle_target}`
      .localeCompare(`${right.route_key}\0${right.status}\0${right.resource_type}\0${right.is_navigation}\0${right.same_origin_bundle_target}`)
  ));
  return {
    count: Math.min(255, evidence.browserNon2xxResponses.length),
    truncated,
    responses,
  };
}

function candidateAdminResponseShape(
  page: Page | null,
  response: Response | null,
): {
  status: number | "unavailable" | "invalid";
  routeKey: CandidateBrowserResponseRoute | "unavailable";
  resourceType: CandidateRequestFailureResourceType | "unavailable";
  isMainFrameGet: boolean;
  noRedirect: boolean;
} {
  if (!response) {
    return {
      status: "unavailable",
      routeKey: "unavailable",
      resourceType: "unavailable",
      isMainFrameGet: false,
      noRedirect: false,
    };
  }
  const request = response.request();
  let isMainFrame = false;
  try { isMainFrame = page !== null && request.frame() === page.mainFrame(); } catch { /* fail closed */ }
  let url: URL | null = null;
  try { url = new URL(response.url()); } catch { /* fail closed */ }
  const noRedirect = !request.redirectedFrom() && !request.redirectedTo();
  return {
    status: safeHttpStatus(response.status()),
    routeKey: candidateBrowserResponseRoute(request),
    resourceType: candidateRequestResourceType(request),
    isMainFrameGet: isMainFrame
      && request.method() === "GET"
      && request.resourceType() === "document"
      && request.isNavigationRequest()
      && url !== null
      && url.origin === origin
      && url.pathname === "/admin"
      && url.search === ""
      && url.hash === "",
    noRedirect,
  };
}

async function currentCandidateContextCspCount(context: BrowserContext): Promise<number | "unavailable"> {
  let total = 0;
  for (const page of context.pages()) {
    if (page.isClosed()) continue;
    try {
      total = Math.min(255, total + await page.evaluate(() => (
        (window as unknown as { __candidateCspViolations?: CspEvidence[] }).__candidateCspViolations?.length ?? 0
      )));
    } catch {
      return "unavailable";
    }
  }
  return total;
}

function candidateAdmin404ConsoleCount(evidence: RequestEvidence): number {
  return Math.min(255, [...evidence.consoleErrorGroups.values()]
    .filter((entry) => entry.category === "resource_http" && entry.family === "unavailable" && entry.http_status === 404)
    .reduce((count, entry) => count + entry.count, 0));
}

function allowOwnedAdminNotFoundConsoleError(
  evidence: RequestEvidence,
  page: Page,
  apiStatus: number | "unavailable" | "invalid",
  response: Response | null,
  cspViolationCount: number | "unavailable",
): boolean {
  const shape = candidateAdminResponseShape(page, response);
  const ledger = evidence.browserNon2xxResponses;
  const adminEntries = ledger.filter((record) => record.response === response
    && record.page === page
    && record.route_key === "admin_page"
    && record.status === 404
    && record.resource_type === "document"
    && record.is_navigation);
  const exactAdminEntry = adminEntries[0];
  const hasOnlyOwnedNon2xxResponses = !evidence.browserNon2xxResponsesTruncated
    && adminEntries.length === 1
    && ledger.every((record) => record === exactAdminEntry || (
      record.status === 307
      && (record.route_key === "hero_image_api" || record.route_key === "rank_image_api")
      && record.resource_type === "image"
      && !record.is_navigation
      && record.same_origin_bundle_target
      && record.method === "GET"
    ));
  const console404Count = candidateAdmin404ConsoleCount(evidence);
  const consoleOtherCount = evidence.consoleErrors - console404Count;
  const noConsoleError = evidence.consoleErrors === 0 && evidence.consoleErrorGroups.size === 0;
  const oneExpectedConsoleError = evidence.consoleErrors === 1
    && !evidence.consoleErrorsTruncated
    && console404Count === 1
    && consoleOtherCount === 0
    && evidence.consoleErrorGroups.size === 1
    && [...evidence.consoleErrorGroups.values()].every((entry) => (
      entry.category === "resource_http"
      && entry.family === "unavailable"
      && entry.http_status === 404
      && entry.count === 1
    ));
  const validOwnedProbe = apiStatus === 404
    && shape.status === 404
    && shape.routeKey === "admin_page"
    && shape.resourceType === "document"
    && shape.isMainFrameGet
    && shape.noRedirect
    && hasOnlyOwnedNon2xxResponses
    && (noConsoleError || oneExpectedConsoleError)
    && !evidence.consoleErrorsTruncated
    && evidence.pageErrors === 0
    && evidence.failedLocalRequests.size === 0
    && evidence.policyRequestFailureCount === 0
    && evidence.externalOrigins.size === 0
    && cspViolationCount === 0;
  if (!validOwnedProbe) return false;
  if (oneExpectedConsoleError) {
    const key = ["resource_http", "unavailable", "404"].join("\0");
    evidence.consoleErrorGroups.delete(key);
    evidence.consoleErrors = Math.max(0, evidence.consoleErrors - 1);
  }
  return true;
}

function emitCandidateAdminDenialDiagnostic(
  testInfo: TestInfo,
  evidence: RequestEvidence,
  apiStatus: number | "unavailable" | "invalid",
  response: Response | null,
  browserPage: Page | null,
  cspViolationCount: number | "unavailable",
): void {
  const shape = candidateAdminResponseShape(browserPage, response);
  const summary = candidateBrowserNon2xxResponseSummary(evidence);
  const admin404Count = summary.responses
    .filter((entry) => entry.route_key === "admin_page" && entry.status === 404)
    .reduce((count, entry) => count + entry.count, 0);
  const console404Count = candidateAdmin404ConsoleCount(evidence);
  console.info("[candidate-admin-denial-diagnostic] ", JSON.stringify({
    project: testInfo.project.name,
    journey: "candidate:anonymous-public-routes",
    checkpoint: "admin_denial_probe",
    api_status: apiStatus,
    browser_status: shape.status,
    browser_route_key: shape.routeKey,
    browser_resource_type: shape.resourceType,
    browser_is_main_frame_get: shape.isMainFrameGet,
    browser_no_redirect: shape.noRedirect,
    non_2xx_count: summary.count,
    non_2xx_truncated: summary.truncated,
    non_2xx_responses: summary.responses,
    admin_404_count: admin404Count,
    console_truncated: evidence.consoleErrorsTruncated,
    console_404_count: console404Count,
    console_other_count: Math.max(0, evidence.consoleErrors - console404Count),
    failed_local_count: Math.min(255, evidence.failedLocalRequests.size),
    external_origin_count: Math.min(255, evidence.externalOrigins.size),
    page_error_count: Math.min(255, evidence.pageErrors),
    csp_violation_count: cspViolationCount === "unavailable" ? "unavailable" : Math.min(255, cspViolationCount),
  } satisfies CandidateAdminDenialDiagnostic));
}

function candidateRequestResourceType(request: Request): CandidateRequestFailureResourceType {
  const resourceType = request.resourceType();
  switch (resourceType) {
    case "document":
    case "stylesheet":
    case "image":
    case "font":
    case "script":
    case "fetch":
    case "xhr":
    case "media":
      return resourceType;
    default:
      return "other";
  }
}

function candidatePageForRequest(request: Request): Page | null {
  try {
    return request.frame().page();
  } catch {
    return null;
  }
}

function safeCandidatePageUrl(page: Page): string | null {
  try {
    const currentUrl = page.url();
    return currentUrl ? new URL(currentUrl).href : null;
  } catch {
    return null;
  }
}

function trackCandidatePageImageRequest(evidence: RequestEvidence, page: Page, request: Request): void {
  if (request.resourceType() !== "image" || request.isNavigationRequest()) return;
  let requestUrl: URL;
  try {
    requestUrl = new URL(request.url());
  } catch {
    return;
  }
  let frameUrl: string | null = null;
  let mainFrame = false;
  try {
    const frame = request.frame();
    frameUrl = frame.url() ? new URL(frame.url()).href : null;
    mainFrame = frame === page.mainFrame();
  } catch { /* frame identity remains unavailable and the failure stays strict */ }
  evidence.pageImageRequestMetadata.set(request, {
    page,
    requestUrl: requestUrl.href,
    frameUrl,
    mainFrame,
    navigation: evidence.activePageImageNavigation.get(page) ?? null,
  });
  if (requestUrl.origin !== origin) return;
  let pending = evidence.pendingPageImageRequests.get(page);
  if (!pending) {
    pending = new Set<Request>();
    evidence.pendingPageImageRequests.set(page, pending);
  }
  pending.add(request);
  let requestedUrls = evidence.requestedPageImageUrls.get(page);
  if (!requestedUrls) {
    requestedUrls = new Set<string>();
    evidence.requestedPageImageUrls.set(page, requestedUrls);
  }
  requestedUrls.add(request.url());
  evidence.pageByImageRequest.set(request, page);
}

function finishCandidatePageImageRequest(evidence: RequestEvidence, request: Request): void {
  const page = evidence.pageByImageRequest.get(request);
  if (page) {
    const pending = evidence.pendingPageImageRequests.get(page);
    pending?.delete(request);
    if (pending?.size === 0) evidence.pendingPageImageRequests.delete(page);
  }
  evidence.pageByImageRequest.delete(request);
  evidence.pageImageRequestMetadata.delete(request);
}

function candidatePageImageSourceClass(requestUrl: string): CandidatePageImageSourceClass {
  try {
    const url = new URL(requestUrl);
    if (url.origin !== origin) return "external";
    if (/^\/api\/v1\/content\/game-assets\/heroes\/[^/]+\.png$/u.test(url.pathname)) return "hero_asset";
    if (/^\/api\/v1\/content\/game-assets\/ranks\/[^/]+\.webp$/u.test(url.pathname)) return "rank_asset";
    if (url.pathname.startsWith("/assets/")) return "other_public_asset";
    if (url.pathname.startsWith("/api/v1/content/")) return "other_public_asset";
    return "other_local";
  } catch {
    return "invalid";
  }
}

function recordCandidatePageImageFailure(
  evidence: RequestEvidence,
  request: Request,
  ownership: CandidateRequestOwnership,
): void {
  const metadata = evidence.pageImageRequestMetadata.get(request);
  const checkpoint = metadata?.navigation?.checkpoint;
  if (!metadata || !checkpoint || evidence.journey !== "candidate:anonymous-public-routes") return;
  let byCheckpoint = evidence.pageImageFailures.get(metadata.page);
  if (!byCheckpoint) {
    byCheckpoint = new Map();
    evidence.pageImageFailures.set(metadata.page, byCheckpoint);
  }
  let countByCheckpoint = evidence.pageImageFailureCounts.get(metadata.page);
  if (!countByCheckpoint) {
    countByCheckpoint = new Map();
    evidence.pageImageFailureCounts.set(metadata.page, countByCheckpoint);
  }
  const previousCount = countByCheckpoint.get(checkpoint) ?? 0;
  countByCheckpoint.set(checkpoint, Math.min(255, previousCount + 1));
  if (previousCount >= 255) {
    let truncated = evidence.pageImageFailuresTruncated.get(metadata.page);
    if (!truncated) {
      truncated = new Set();
      evidence.pageImageFailuresTruncated.set(metadata.page, truncated);
    }
    truncated.add(checkpoint);
  }
  let failures = byCheckpoint.get(checkpoint);
  if (!failures) {
    failures = [];
    byCheckpoint.set(checkpoint, failures);
  }
  if (failures.length >= 64) {
    let truncated = evidence.pageImageFailuresTruncated.get(metadata.page);
    if (!truncated) {
      truncated = new Set();
      evidence.pageImageFailuresTruncated.set(metadata.page, truncated);
    }
    truncated.add(checkpoint);
    return;
  }
  failures.push({ ...metadata, ownership });
}

function candidatePageImageDocumentRelation(failure: CandidatePageImageFailure): CandidatePageImageDocumentRelation {
  const navigation = failure.navigation;
  if (!failure.mainFrame || !failure.frameUrl || !navigation?.sourceUrl || !navigation.destinationUrl) return "unknown";
  try {
    const sourceUrl = new URL(navigation.sourceUrl).href;
    const destinationUrl = new URL(navigation.destinationUrl).href;
    const requestFrameUrl = new URL(failure.frameUrl).href;
    if (sourceUrl === destinationUrl) return "same_url_ambiguous";
    if (requestFrameUrl === sourceUrl) return "old_document";
    if (requestFrameUrl === destinationUrl) return "destination_document";
    return "unknown";
  } catch {
    return "unknown";
  }
}

async function emitCandidatePageImageStateDiagnostic(page: Page, evidence: RequestEvidence): Promise<void> {
  try {
    await collectCandidatePageImageStateDiagnostic(page, evidence);
  } catch {
    // Diagnostic collection must never replace a strict request-policy failure.
  }
}

async function collectCandidatePageImageStateDiagnostic(page: Page, evidence: RequestEvidence): Promise<void> {
  const failuresByCheckpoint = evidence.pageImageFailures.get(page);
  if (!failuresByCheckpoint?.size) return;
  for (const [checkpoint, failures] of failuresByCheckpoint) {
    if (failures.length === 0) continue;
    let stateByUrl = new Map<string, { current_selection: CandidatePageImageSelection; decode_state: CandidatePageImageDecodeState }>();
    let pageStatesUnavailable = page.isClosed();
    if (!pageStatesUnavailable) {
      let timeout: ReturnType<typeof setTimeout> | undefined;
      try {
        const pageEvaluation = page.evaluate(async (requestUrls) => Promise.all(requestUrls.map(async (requestUrl) => {
          const matching = [...document.images].filter((image) => image.currentSrc === requestUrl);
          if (matching.length === 0) {
            return { request_url: requestUrl, current_selection: "not_current_src" as const, decode_state: "not_selected" as const };
          }
          const image = matching[0]!;
          if (!image.complete) {
            return { request_url: requestUrl, current_selection: "current_src" as const, decode_state: "incomplete" as const };
          }
          if (image.naturalWidth <= 0 || image.naturalHeight <= 0) {
            return { request_url: requestUrl, current_selection: "current_src" as const, decode_state: "zero_dimensions" as const };
          }
          const decoded = await Promise.race([
            image.decode().then(() => true, () => false),
            new Promise<boolean>((resolve) => setTimeout(() => resolve(false), 1_000)),
          ]);
          return {
            request_url: requestUrl,
            current_selection: "current_src" as const,
            decode_state: decoded ? "decoded" as const : "incomplete" as const,
          };
        })), [...new Set(failures.map((failure) => failure.requestUrl))]);
        const completedEvaluation = pageEvaluation.then(
          (states) => ({ kind: "complete" as const, states }),
          () => ({ kind: "unavailable" as const }),
        );
        const deadline = new Promise<{ kind: "deadline" }>((resolve) => {
          timeout = setTimeout(() => resolve({ kind: "deadline" }), 1_500);
        });
        const result = await Promise.race([completedEvaluation, deadline]);
        if (result.kind === "complete") {
          pageStatesUnavailable = false;
          stateByUrl = new Map(result.states.map((state) => [state.request_url, {
            current_selection: state.current_selection,
            decode_state: state.decode_state,
          }]));
        } else {
          pageStatesUnavailable = true;
        }
      } catch {
        pageStatesUnavailable = true;
      } finally {
        if (timeout) clearTimeout(timeout);
      }
    }
    const groups = new Map<string, CandidatePageImageStateEntry>();
    const observedGroupKeys = new Set<string>();
    const wasTruncated = evidence.pageImageFailuresTruncated.get(page)?.has(checkpoint) ?? false;
    for (const failure of failures) {
      const state = stateByUrl.get(failure.requestUrl) ?? {
        current_selection: pageStatesUnavailable ? "unavailable" as const : "not_current_src" as const,
        decode_state: pageStatesUnavailable ? "unavailable" as const : "not_selected" as const,
      };
      const entry: CandidatePageImageStateEntry = {
        source_class: candidatePageImageSourceClass(failure.requestUrl),
        document_relation: candidatePageImageDocumentRelation(failure),
        current_selection: state.current_selection,
        decode_state: state.decode_state,
        ownership: failure.ownership,
        count: 1,
      };
      const key = `${entry.source_class}\0${entry.document_relation}\0${entry.current_selection}\0${entry.decode_state}\0${entry.ownership}`;
      observedGroupKeys.add(key);
      const existing = groups.get(key);
      if (existing) existing.count = Math.min(255, existing.count + 1);
      else if (groups.size < 8) groups.set(key, entry);
    }
    const totalFailureCount = evidence.pageImageFailureCounts.get(page)?.get(checkpoint) ?? failures.length;
    const payload: CandidatePageImageStateDiagnostic = {
      project: evidence.project,
      journey: "candidate:anonymous-public-routes",
      checkpoint,
      failure_count: totalFailureCount,
      truncated: wasTruncated || observedGroupKeys.size > groups.size,
      image_states: [...groups.values()].sort((left, right) => (
        `${left.source_class}\0${left.document_relation}\0${left.current_selection}\0${left.decode_state}\0${left.ownership}`
          .localeCompare(`${right.source_class}\0${right.document_relation}\0${right.current_selection}\0${right.decode_state}\0${right.ownership}`)
      )),
    };
    try {
      console.info("[candidate-page-image-state-diagnostic] ", JSON.stringify(payload));
    } catch { /* diagnostics must not replace the strict request assertion */ }
  }
  failuresByCheckpoint.clear();
  evidence.pageImageFailureCounts.delete(page);
  evidence.pageImageFailuresTruncated.delete(page);
  evidence.pageImageFailures.delete(page);
}

function candidateRequestFailureCode(
  errorText: string | null | undefined,
  engine: CandidateRequestEngine,
  cancellationTracker: CandidateRequestCancellationTracker,
): CandidateRequestFailureCode {
  if (cancellationTracker.isRecognizedCancellation(engine, errorText)) return "aborted";
  if (!errorText) return "unknown";
  const error = errorText.toUpperCase();
  if (error.includes("ERR_BLOCKED_BY_CSP") || error.includes("BLOCKED_BY_CSP")) return "blocked_csp";
  if (error.includes("ERR_BLOCKED_BY_RESPONSE") || error.includes("ERR_CORS")
    || error.includes("CROSS_ORIGIN") || error.includes("CORP") || error.includes("COEP")) {
    return "blocked_response_policy";
  }
  if (error.includes("ERR_BLOCKED_BY_CLIENT") || error.includes("ERR_BLOCKED_BY_ADMINISTRATOR")) {
    return "blocked_client";
  }
  if (error.includes("ERR_NAME_NOT_RESOLVED") || error.includes("DNS")) return "dns";
  if (error.includes("TIMED_OUT") || error.includes("TIMEOUT")) return "timeout";
  if (error.includes("ERR_CONNECTION")) return "connection";
  if (error.includes("ERR_NETWORK") || error.includes("INTERNET_DISCONNECTED")
    || error.includes("ADDRESS_UNREACHABLE") || error.includes("TUNNEL_CONNECTION_FAILED")) {
    return "network";
  }
  return "other";
}

function candidateRequestMethod(method: string): CandidateRequestMethod {
  switch (method.toUpperCase()) {
    case "GET":
    case "POST":
    case "PUT":
    case "PATCH":
    case "DELETE":
    case "HEAD":
    case "OPTIONS": return method.toUpperCase() as CandidateRequestMethod;
    default: return "other";
  }
}

function candidateRequestDepartureForPage(
  evidence: RequestEvidence,
  page: Page,
): { departure: CandidatePageDepartureDiagnosticContext | null; pageRelation: CandidateRequestPageRelation } {
  const samePage = evidence.activeDeparturesByPage.get(page);
  if (samePage) return { departure: samePage, pageRelation: "same_page" };
  if (evidence.activeDepartureScopes.size === 1) {
    const [departure] = evidence.activeDepartureScopes;
    if (departure) return { departure, pageRelation: "other_page" };
  }
  return { departure: null, pageRelation: "unavailable" };
}

function candidateRequestDiagnosticMetadata(
  evidence: RequestEvidence,
  page: Page,
  request: Request,
): CandidateRequestDiagnosticMetadata {
  let frameRelation: CandidateRequestFrameRelation = "unavailable";
  try {
    frameRelation = request.frame() === page.mainFrame() ? "main_frame" : "subframe";
  } catch { /* frame ownership remains unavailable */ }
  let prefetchHint = false;
  try {
    const headers = request.headers();
    prefetchHint = (typeof headers["next-router-prefetch"] === "string"
      && headers["next-router-prefetch"].length > 0)
      || (typeof headers["next-router-segment-prefetch"] === "string"
        && headers["next-router-segment-prefetch"].length > 0);
  } catch { /* only the closed presence bit is diagnostic */ }
  const departure = candidateRequestDepartureForPage(evidence, page);
  return {
    requestPage: page,
    tournamentLinkStart: departure.pageRelation === "same_page" ? departure.departure?.tournamentLinkPhase : undefined,
    method: candidateRequestMethod(request.method()),
    pageRelation: departure.pageRelation,
    frameRelation,
    targetFamily: candidatePolicyRouteFamilyFromUrl(request.url()),
    sameOriginRscFetch: isCandidateSameOriginRscFetch(request),
    prefetchHint,
    departure: departure.departure,
  };
}

function signalCandidateRequestLedgerChange(evidence: RequestEvidence, page: Page): void {
  const waiters = evidence.requestLedgerWaitersByPage.get(page);
  if (!waiters) return;
  for (const resolve of [...waiters]) resolve();
}

function waitForCandidateRequestLedgerChange(
  evidence: RequestEvidence,
  page: Page,
  shouldWait: () => boolean,
  timeoutMs: number,
): Promise<boolean> {
  if (!shouldWait()) return Promise.resolve(true);
  return new Promise((resolve) => {
    let settled = false;
    const timer: { handle: ReturnType<typeof setTimeout> | undefined } = { handle: undefined };
    const finish = (changed: boolean): void => {
      if (settled) return;
      settled = true;
      if (timer.handle !== undefined) clearTimeout(timer.handle);
      const waiters = evidence.requestLedgerWaitersByPage.get(page);
      waiters?.delete(onChange);
      if (waiters?.size === 0) evidence.requestLedgerWaitersByPage.delete(page);
      resolve(changed);
    };
    const onChange = (): void => {
      if (!shouldWait()) finish(true);
    };
    let waiters = evidence.requestLedgerWaitersByPage.get(page);
    if (!waiters) {
      waiters = new Set<() => void>();
      evidence.requestLedgerWaitersByPage.set(page, waiters);
    }
    waiters.add(onChange);
    timer.handle = setTimeout(() => finish(false), timeoutMs);
    // Recheck after subscribing so a completion between the initial snapshot and
    // subscription cannot be lost.
    if (!shouldWait()) finish(true);
  });
}

function trackCandidateRequestDiagnosticStart(evidence: RequestEvidence, page: Page, request: Request): void {
  const metadata = candidateRequestDiagnosticMetadata(evidence, page, request);
  evidence.requestDiagnosticMetadata.set(request, metadata);
  recordCandidateRscDrainRequestStart(evidence, page, request);
  let inFlight = evidence.inFlightRequestsByPage.get(page);
  if (!inFlight) {
    inFlight = new Set<Request>();
    evidence.inFlightRequestsByPage.set(page, inFlight);
  }
  if (inFlight.size < 512) {
    inFlight.add(request);
    signalCandidateRequestLedgerChange(evidence, page);
  } else if (metadata.sameOriginRscFetch) {
    evidence.rscRequestLedgerOverflowByPage.add(page);
    signalCandidateRequestLedgerChange(evidence, page);
  }
}

function recordCandidateRscDrainRequestStart(evidence: RequestEvidence, page: Page, request: Request): void {
  const metadata = evidence.requestDiagnosticMetadata.get(request);
  const activeDrain = evidence.activeRscDrainByPage.get(page);
  if (!metadata?.sameOriginRscFetch || !activeDrain) return;
  if (activeDrain.readinessFramesActive) activeDrain.rscRequestStartedDuringReadinessFrame = true;
  if (activeDrain.observedRequests.has(request)) return;
  if (activeDrain.observedRequests.size >= 512) {
    evidence.rscRequestLedgerOverflowByPage.add(page);
    return;
  }
  activeDrain.observedRequests.add(request);
}

function finishCandidateRequestDiagnostic(evidence: RequestEvidence, request: Request): void {
  const metadata = evidence.requestDiagnosticMetadata.get(request);
  if (!metadata?.requestPage) return;
  const activeDrain = evidence.activeRscDrainByPage.get(metadata.requestPage);
  if (metadata.sameOriginRscFetch && activeDrain?.observedRequests.has(request)) {
    activeDrain.terminalCount = Math.min(512, activeDrain.terminalCount + 1);
  }
  const inFlight = evidence.inFlightRequestsByPage.get(metadata.requestPage);
  inFlight?.delete(request);
  if (inFlight?.size === 0) evidence.inFlightRequestsByPage.delete(metadata.requestPage);
  signalCandidateRequestLedgerChange(evidence, metadata.requestPage);
}

function recordCandidateRscDrainRequestFailure(evidence: RequestEvidence, request: Request): void {
  const metadata = evidence.requestDiagnosticMetadata.get(request);
  if (!metadata?.sameOriginRscFetch || !metadata.requestPage) return;
  const activeDrain = evidence.activeRscDrainByPage.get(metadata.requestPage);
  if (!activeDrain?.pendingSnapshotRequests.has(request)) return;
  activeDrain.requestFailureCount = Math.min(512, activeDrain.requestFailureCount + 1);
}

function candidateRequestTargetRelation(
  metadata: CandidateRequestDiagnosticMetadata,
): CandidateRequestTargetRelation {
  const departure = metadata.departure;
  if (!departure) return "not_applicable";
  if (metadata.targetFamily === "unknown") return "unknown";
  const matchesSource = departure.sourceFamily !== "unknown" && metadata.targetFamily === departure.sourceFamily;
  const matchesDestination = departure.destinationFamily !== "unknown" && metadata.targetFamily === departure.destinationFamily;
  if (matchesSource && matchesDestination) return "source_and_target_family_match";
  if (matchesSource) return "source_family_match";
  if (matchesDestination) return "target_family_match";
  if (departure.sourceFamily !== "unknown" || departure.destinationFamily !== "unknown") return "other_family";
  return "unknown";
}

function recordCandidateRequestFailure(
  evidence: RequestEvidence,
  request: Request,
  pathname: string,
  familyOverride?: CandidateRequestFailureFamily,
  failureOverride?: CandidateRequestFailureCode,
  ownershipOverride?: CandidateRequestOwnership,
): void {
  if (!familyOverride) evidence.failedLocalRequests.add(pathname);
  if (evidence.policyRequestFailureCount >= 254) {
    evidence.policyRequestFailureCount = 255;
    evidence.policyRequestFailuresTruncated = true;
    return;
  }
  evidence.policyRequestFailureCount += 1;
  const diagnostic = evidence.requestDiagnosticMetadata.get(request)
    ?? (() => {
      const page = candidatePageForRequest(request);
      return page ? candidateRequestDiagnosticMetadata(evidence, page, request) : {
        requestPage: null,
        method: candidateRequestMethod(request.method()),
        pageRelation: "unavailable" as const,
        frameRelation: "unavailable" as const,
        targetFamily: "unknown" as const,
        sameOriginRscFetch: false,
        prefetchHint: false,
        departure: null,
      };
    })();
  if (!evidence.requestDiagnosticMetadata.has(request) && diagnostic.requestPage) {
    evidence.requestDiagnosticMetadata.set(request, diagnostic);
  }
  const departure = diagnostic.departure;
  const entry: CandidateRequestFailureEntry = {
    family: familyOverride ?? candidateRequestFailureFamily(request, pathname),
    resource_type: candidateRequestResourceType(request),
    is_navigation: request.isNavigationRequest(),
    failure: failureOverride ?? candidateRequestFailureCode(
      request.failure()?.errorText,
      evidence.engine,
      evidence.requestCancellationTracker,
    ),
    count: 1,
    ownership: ownershipOverride ?? evidence.requestCancellationTracker.failureOwnership(request),
    method: diagnostic.method,
    departure_checkpoint: departure?.checkpoint ?? "none",
    departure_action: departure?.action ?? "not_applicable",
    departure_result: departure?.result ?? "not_applicable",
    page_relation: diagnostic.pageRelation,
    frame_relation: diagnostic.frameRelation,
    target_relation: candidateRequestTargetRelation(diagnostic),
  };
  const key = [
    entry.family,
    entry.resource_type,
    entry.is_navigation,
    entry.failure,
    entry.ownership,
    entry.method,
    diagnostic.departure?.id ?? "none",
    diagnostic.targetFamily,
    entry.page_relation,
    entry.frame_relation,
  ].join("\0");
  const existing = evidence.policyRequestFailures.get(key);
  if (existing) {
    existing.entry.count = Math.min(255, existing.entry.count + 1);
  } else if (evidence.policyRequestFailures.size < 8) {
    evidence.policyRequestFailures.set(key, { entry, diagnostic });
  } else {
    evidence.policyRequestFailuresTruncated = true;
  }
}

function emitCandidateRequestFailureDiagnostic(evidence: RequestEvidence): void {
  if (evidence.requestFailureDiagnosticEmitted || evidence.policyRequestFailureCount === 0) return;
  evidence.requestFailureDiagnosticEmitted = true;
  try {
    const failures = [...evidence.policyRequestFailures.values()].map(({ entry, diagnostic }): CandidateRequestFailureEntry => ({
      ...entry,
      departure_checkpoint: diagnostic.departure?.checkpoint ?? "none",
      departure_action: diagnostic.departure?.action ?? "not_applicable",
      departure_result: diagnostic.departure?.result ?? "not_applicable",
      page_relation: diagnostic.pageRelation,
      frame_relation: diagnostic.frameRelation,
      target_relation: candidateRequestTargetRelation(diagnostic),
    })).sort((left, right) => (
      [left.family, left.resource_type, left.is_navigation, left.failure, left.ownership, left.method,
        left.departure_checkpoint, left.departure_action, left.departure_result, left.page_relation,
        left.frame_relation, left.target_relation].join("\0")
        .localeCompare([right.family, right.resource_type, right.is_navigation, right.failure, right.ownership, right.method,
          right.departure_checkpoint, right.departure_action, right.departure_result, right.page_relation,
          right.frame_relation, right.target_relation].join("\0"))
    ));
    const payload: CandidateRequestFailureDiagnostic = {
      project: evidence.project,
      journey: evidence.journey,
      checkpoint: "policy_requests",
      failure_count: evidence.policyRequestFailureCount,
      failures,
      truncated: evidence.policyRequestFailuresTruncated,
    };
    console.info("[candidate-request-failure-diagnostic]", JSON.stringify(payload));
  } catch {
    // Diagnostics must not replace the strict request-policy assertion.
  }
}

function candidateCspDirectiveCategory(value: string): CandidateCspProbeDiagnosticEvent["directive"] {
  if (value === "script-src" || value === "script-src-elem") return "script";
  if (value === "img-src") return "image";
  if (value === "connect-src") return "connect";
  return "other";
}

function candidateCspBlockedUriCategory(value: string): CandidateCspProbeDiagnosticEvent["blocked_uri"] {
  if (value === "inline") return "inline";
  if (value === candidateCspProbeImageUrl) return "probe_image";
  if (value === candidateCspProbeFetchUrl) return "probe_fetch";
  return "other";
}

async function emitCandidateCspProbeDiagnostic(
  page: Page,
  testInfo: TestInfo,
  evidence: RequestEvidence,
  beforeCount: number,
  checkpoint: CandidateCspProbeCheckpoint,
  documentCspPresent: boolean,
  documentCspPolicy: CandidateDocumentCspPolicy,
): Promise<void> {
  let observedAfterCount = beforeCount;
  let observedEvents: CspEvidence[] = [];
  let inlineExecuted: boolean | "unavailable" = "unavailable";
  let nonceControlExecuted: boolean | "unavailable" = "unavailable";
  if (!page.isClosed()) {
    try {
      const observed = await page.evaluate((startCount) => {
        const state = window as unknown as {
          __candidateCspViolations?: CspEvidence[];
          __candidateInlineProbe?: boolean;
          __candidateNonceControlExecuted?: boolean;
        };
        const violations = Array.isArray(state.__candidateCspViolations)
          ? state.__candidateCspViolations
          : [];
        return {
          afterCount: violations.length,
          events: violations.slice(startCount, startCount + 255),
          inlineExecuted: typeof state.__candidateInlineProbe === "boolean"
            ? state.__candidateInlineProbe
            : "unavailable" as const,
          nonceControlExecuted: typeof state.__candidateNonceControlExecuted === "boolean"
            ? state.__candidateNonceControlExecuted
            : "unavailable" as const,
        };
      }, beforeCount);
      observedAfterCount = observed.afterCount;
      observedEvents = observed.events;
      inlineExecuted = observed.inlineExecuted;
      nonceControlExecuted = observed.nonceControlExecuted;
    } catch {
      // A closed or unavailable page is represented with bounded fallback values.
    }
  }
  const boundedBefore = Math.min(255, Math.max(0, beforeCount));
  const boundedAfter = Math.max(boundedBefore, Math.min(255, observedAfterCount));
  const deltaCount = Math.min(255, boundedAfter - boundedBefore);
  const events = observedEvents.slice(0, Math.min(deltaCount, 8)).map((event) => ({
    directive: candidateCspDirectiveCategory(event.effectiveDirective),
    disposition: event.disposition === "enforce" || event.disposition === "report"
      ? event.disposition
      : "other" as const,
    blocked_uri: candidateCspBlockedUriCategory(event.blockedURI),
  }));
  const routeCount = (kind: CandidateCspProbeKind, field: "hit_count" | "abort_count"): number => (
    Math.min(255, Math.max(0, evidence.cspProbeRoutes[kind][field]))
  );
  const payload = {
    project: testInfo.project.name,
    journey: "candidate:public-content-rendering",
    checkpoint,
    before_count: boundedBefore,
    after_count: boundedAfter,
    delta_count: deltaCount,
    event_count: deltaCount,
    events_truncated: deltaCount > events.length,
    events,
    inline_executed: inlineExecuted,
    nonce_control_executed: nonceControlExecuted,
    document_csp_present: documentCspPresent,
    document_csp_policy: documentCspPolicy,
    image_route_hit_count: routeCount("image", "hit_count"),
    image_route_abort_count: routeCount("image", "abort_count"),
    fetch_route_hit_count: routeCount("fetch", "hit_count"),
    fetch_route_abort_count: routeCount("fetch", "abort_count"),
  };
  try {
    console.info("[candidate-csp-probe-diagnostic]", JSON.stringify(payload));
  } catch {
    // Diagnostics must not replace the strict CSP probe assertions.
  }
}

function emitCandidateApiStatusDiagnostic(
  context: BrowserContext,
  operation: CandidateApiOperation,
  expectedStatus: number,
  actualStatus: number,
): void {
  const evidence = evidenceByContext.get(context);
  if (!evidence || evidence.project !== "desktop-chromium" || evidence.journey !== "candidate:user-workflow"
    || ![expectedStatus, actualStatus].every((status) => Number.isSafeInteger(status) && status >= 100 && status <= 599)) {
    return;
  }
  const payload: CandidateApiStatusDiagnostic = {
    project: "desktop-chromium",
    journey: "candidate:user-workflow",
    operation,
    expected_status: expectedStatus,
    actual_status: actualStatus,
  };
  try {
    console.info("[candidate-api-status-diagnostic]", JSON.stringify(payload));
  } catch {
    // Diagnostics must not replace the original status assertion.
  }
}

function emitCandidatePolicyStateDiagnostic(evidence: RequestEvidence): void {
  const allowedPublicIdentity = candidateProjectNames.has(evidence.project)
    && candidatePublicPolicyStateJourneys.has(evidence.journey);
  const allowedUserWorkflowIdentity = evidence.project === "desktop-chromium"
    && evidence.journey === "candidate:user-workflow";
  if (
    evidence.policyStateDiagnosticEmitted
    || (!allowedPublicIdentity && !allowedUserWorkflowIdentity)
  ) return;
  evidence.policyStateDiagnosticEmitted = true;
  try {
    const consoleErrors = [...evidence.consoleErrorGroups.values()]
      .sort((left, right) => `${left.category}:${left.family}:${left.http_status}`.localeCompare(`${right.category}:${right.family}:${right.http_status}`));
    const pageErrors = [...evidence.pageErrorGroups.entries()]
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([error_class, count]) => ({ error_class, count }));
    const pageErrorDetails = [...evidence.pageErrorDetailGroups.values()]
      .sort((left, right) => candidatePolicyPageErrorDetailKey(left).localeCompare(candidatePolicyPageErrorDetailKey(right)));
    const payload: CandidatePolicyStateDiagnostic = {
      project: evidence.project,
      journey: evidence.journey,
      checkpoint: "assert_policy",
      external_origin_count: Math.min(255, evidence.externalOrigins.size),
      failed_local_count: Math.min(255, evidence.failedLocalRequests.size),
      page_error_count: Math.min(255, evidence.pageErrors),
      console_error_count: Math.min(255, evidence.consoleErrors),
      csp_violation_count: Math.min(255, evidence.cspViolations),
      console_truncated: evidence.consoleErrorsTruncated,
      console_errors: consoleErrors,
      page_truncated: evidence.pageErrorsTruncated,
      page_errors: pageErrors,
      page_error_details: pageErrorDetails,
      page_error_failure: evidence.pageErrorFailureDetail === null
        ? null
        : candidatePolicyPageErrorFailureDiagnostic(evidence.pageErrorFailureDetail),
    };
    console.info("[candidate-policy-state-diagnostic] ", JSON.stringify(payload));
  } catch {
    // Diagnostics must not replace the strict request, page-error or console-error assertions.
  }
}

function candidatePolicyPageErrorFailureDiagnostic(
  detail: CandidatePolicyPageErrorFailureDetail,
): CandidatePolicyPageErrorFailureDiagnostic {
  return {
    name: detail.name,
    message: detail.message,
    stack: detail.stack,
    nearby_requests: detail.nearbyRequests.map(({ request, ...correlation }) => ({
      ordinal: correlation.ordinal,
      route: request.route,
      age_at_error_ms: correlation.ageAtErrorMs,
      page_relation: correlation.pageRelation,
      same_origin: true,
      checkpoint: request.checkpoint,
      checkpoint_at_error: correlation.errorCheckpoint,
      departure_action: request.departureAction,
      departure_result: request.departureResult,
      action_at_error: correlation.actionAtError,
      departure_result_at_error: correlation.departureResultAtError,
      method: request.method,
      resource_type: request.resourceType,
      is_navigation: request.isNavigation,
      frame_relation: request.frameRelation,
      rsc_header_present: request.rscHeaderPresent,
      prefetch_header_present: request.prefetchHeaderPresent,
      segment_prefetch_header_present: request.segmentPrefetchHeaderPresent,
      state_tree_header_present: request.stateTreeHeaderPresent,
      pending_at_error: correlation.pendingAtError,
      outcome_at_error: correlation.outcomeAtError,
      outcome: request.outcome,
      http_status: request.httpStatus,
      failure_code: request.failureCode,
      ownership: request.ownership,
    })),
      nearby_requests_truncated: detail.nearbyRequestsTruncated,
  };
}

function candidateWorkflowErrorClass(error: unknown): CandidateWorkflowErrorClass {
  if (!(error instanceof Error)) return "unavailable";
  switch (error.name) {
    case "TimeoutError": return "timeout";
    case "AssertionError": return "assertion";
    case "TypeError": return "type_error";
    case "ReferenceError": return "reference_error";
    case "RangeError": return "range_error";
    case "Error": return "error";
    default: return "other";
  }
}

function candidateWorkflowCleanupErrorClass(error: unknown): CandidateWorkflowCleanupErrorClass {
  try {
    if (!(error instanceof Error)) return "unavailable";
    switch (error.name) {
      case "TimeoutError": return "timeout";
      case "TypeError": return "type_error";
      case "ReferenceError": return "reference_error";
      case "RangeError": return "range_error";
      case "Error": return "error";
      default: return "other";
    }
  } catch {
    return "other";
  }
}

function emitCandidateWorkflowCleanupDiagnostic(
  testInfo: TestInfo,
  primaryFailurePresent: boolean,
  logoutFailureCount: number,
  logoutFailures: CandidateWorkflowCleanupFailure[],
): void {
  if (testInfo.project.name !== "desktop-chromium"
    || testInfo.title !== "candidate:user-workflow"
    || !Number.isSafeInteger(logoutFailureCount)
    || logoutFailureCount < 1
    || logoutFailureCount > 14) return;
  try {
    const failures = [...logoutFailures]
      .sort((left, right) => (
        `${left.role}:${left.stage}:${left.expected_status}:${left.actual_status}:${left.error_class}`
      ).localeCompare(
        `${right.role}:${right.stage}:${right.expected_status}:${right.actual_status}:${right.error_class}`,
      ))
      .slice(0, 14);
    if (failures.length < 1) return;
    const payload = {
      project: "desktop-chromium",
      journey: "candidate:user-workflow",
      checkpoint: "user_workflow_cleanup",
      primary_failure_present: primaryFailurePresent,
      logout_failure_count: logoutFailureCount,
      cleanup_truncated: failures.length < logoutFailureCount,
      logout_failures: failures,
    };
    console.info("[candidate-workflow-cleanup-diagnostic]", JSON.stringify(payload));
  } catch {
    // Keep diagnostics from replacing the primary journey or cleanup failure.
  }
}

function clearCandidateWorkflowApiTrace(trace: CandidateWorkflowApiTrace): void {
  trace.operation = "none";
  trace.stage = "none";
  trace.expectedStatus = "unavailable";
  trace.actualStatus = "unavailable";
}

function emitCandidateWorkflowCheckpointDiagnostic(
  testInfo: TestInfo,
  checkpoint: CandidateWorkflowCheckpoint,
  trace: CandidateWorkflowApiTrace,
  error: unknown,
): void {
  if (testInfo.project.name !== "desktop-chromium" || testInfo.title !== "candidate:user-workflow") return;
  try {
    const payload: CandidateWorkflowCheckpointDiagnostic = {
      project: "desktop-chromium",
      journey: "candidate:user-workflow",
      checkpoint,
      api_operation: trace.operation,
      api_stage: trace.stage,
      expected_status: trace.expectedStatus,
      actual_status: trace.actualStatus,
      error_class: candidateWorkflowErrorClass(error),
      invite_flight: trace.inviteFlightFailure,
    };
    console.info("[candidate-workflow-checkpoint-diagnostic] ", JSON.stringify(payload));
  } catch {
    // Preserve the original user-workflow error if diagnostic serialization fails.
  }
}

async function emitCandidateProfileSelectionDiagnostic(
  context: BrowserContext,
  page: Page,
  testInfo: TestInfo,
  heroLocators: Array<ReturnType<Page["getByRole"]>>,
): Promise<void> {
  let poolCount: CandidateProfileDiagnosticValue = "unavailable";
  let poolMembership: CandidateProfileMembership = "unavailable";
  try {
    const response = await context.request.get(`${origin}/api/v1/profiles/me/deadlock`, {
      maxRedirects: 0,
      timeout: 5_000,
    });
    if (response.status() === 200) {
      const payload = await response.json() as { pool?: unknown };
      const pool = payload.pool;
      if (Array.isArray(pool) && pool.every((hero) => typeof hero === "string") && pool.length <= 12) {
        poolCount = pool.length;
        poolMembership = candidateProfileHeroOrder.map((hero) => pool.includes(hero)) as [boolean, boolean, boolean];
      }
    }
  } catch {
    poolCount = "unavailable";
    poolMembership = "unavailable";
  }

  let locatorCounts: CandidateProfileLocatorCounts = "unavailable";
  let selectedFlags: CandidateProfileSelectedFlags = ["unavailable", "unavailable", "unavailable"];
  let selectedBadgeCount: CandidateProfileDiagnosticValue = "unavailable";
  try {
    if (!page.isClosed()) {
      const counts = await Promise.all(heroLocators.map((locator) => locator.count()));
      locatorCounts = counts.map((count) => Math.min(8, count)) as [number, number, number];
      selectedFlags = await Promise.all(heroLocators.map(async (locator, index) => {
        if (counts[index] !== 1) return "unavailable" as const;
        return locator.evaluate((node) => node.classList.contains("selected"));
      })) as CandidateProfileSelectedFlags;
      const badge = page.locator(".tournament-profile-heroes .selected-badge, [data-testid=profile-selected]");
      if (await badge.count() === 1) {
        const text = await badge.innerText();
        const match = /^Выбрано: ([0-3])\/3$/u.exec(text);
        if (match) selectedBadgeCount = Number(match[1]);
      }
    }
  } catch {
    locatorCounts = "unavailable";
    selectedFlags = ["unavailable", "unavailable", "unavailable"];
    selectedBadgeCount = "unavailable";
  }

  try {
    const diagnostic: CandidateProfileSelectionDiagnostic = {
      project: candidateProjectNames.has(testInfo.project.name) ? testInfo.project.name : "other",
      journey: "candidate:user-workflow",
      checkpoint: "hero_selection",
      pool_count: poolCount,
      pool_membership: poolMembership,
      locator_counts: locatorCounts,
      selected_flags: selectedFlags,
      selected_badge_count: selectedBadgeCount,
    };
    console.info("[candidate-profile-selection-diagnostic]", JSON.stringify(diagnostic));
  } catch {
    // Diagnostics must not replace the primary profile interaction failure.
  }
}

function candidateImageFailureCode(errorText: string | null | undefined): CandidateImageFailure {
  if (!errorText) return "unknown";
  const error = errorText.toUpperCase();
  if (error.includes("ERR_BLOCKED_BY_CSP") || error.includes("BLOCKED_BY_CSP")) return "blocked_csp";
  if (error.includes("ERR_BLOCKED_BY_RESPONSE") || error.includes("ERR_CORS")
    || error.includes("CROSS_ORIGIN") || error.includes("CORP") || error.includes("COEP")) {
    return "blocked_cross_origin_policy";
  }
  if (error.includes("ERR_BLOCKED_BY_CLIENT") || error.includes("ERR_BLOCKED_BY_ADMINISTRATOR")) return "blocked_client";
  if (error.includes("ERR_CONTENT_DECODING_FAILED") || error.includes("ERR_IMAGE_DECODING_FAILED")) return "decode";
  if (/ERR_(?:NAME_NOT_RESOLVED|CONNECTION|TIMED_OUT|INTERNET_DISCONNECTED|NETWORK|ADDRESS_UNREACHABLE|TUNNEL_CONNECTION_FAILED)/u.test(error)) {
    return "network";
  }
  return "other";
}

function candidateImageMimeCategory(contentType: string | undefined): CandidateImageMime {
  if (!contentType) return "missing";
  const mime = contentType.split(";", 1)[0]!.trim().toLowerCase();
  if (mime === "image/png") return "image_png";
  if (mime.startsWith("image/")) return "other_image";
  return "other";
}

function requiredEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is required`);
  return value;
}

function exactKeys(value: Record<string, unknown>, keys: string[]): boolean {
  return Object.keys(value).sort().join("\0") === [...keys].sort().join("\0");
}

function sectionHeading(section: PlatformPatchSection): string {
  if (section.objective_key === "urn") return "Урна";
  if (section.objective_key === "unstable_rift") return "Нестабильный разлом";
  if (section.objective_key === "mid_boss") return "Mid Boss";
  return section.title;
}

async function expectDecodedCandidateImage(image: ReturnType<Page["locator"]>): Promise<void> {
  await image.scrollIntoViewIfNeeded();
  await expect.poll(() => image.evaluate((element) => {
    const current = element as HTMLImageElement;
    return current.complete && current.naturalWidth > 0 && current.naturalHeight > 0;
  })).toBe(true);
}

async function expectRenderedPublicPatch(page: Page, patch: PublicPatch): Promise<void> {
  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");
  await withCandidatePageDeparture(page, "navigation", () => page.goto(`/patches/${patch.id}`));
  await expect(page.locator(".patch-article")).toBeVisible();
  await expect(page.locator(".hero-title")).toHaveText(`${formatPatchTitle(patch.title)} - ${formatPatchDate(patch.published_at)}`);
  const sections = page.locator(".patch-section");
  await expect(sections).toHaveCount(patch.sections.length);
  for (const [sectionIndex, section] of patch.sections.entries()) {
    const rendered = sections.nth(sectionIndex);
    await expect(rendered.getByRole("heading", { level: 2 })).toHaveText(sectionHeading(section));
    if (section.mode_name) await expect(rendered.locator(".patch-mode-context")).toHaveText(section.mode_name);
    else await expect(rendered.locator(".patch-mode-context")).toHaveCount(0);
    await expect(rendered.locator(".patch-hero-canonical-name")).toHaveCount(0);
    if (section.kind === "hero" && section.hero_image_url) {
      const image = rendered.locator(".patch-hero-image");
      await expect(image).toHaveCount(1);
      const source = await image.getAttribute("src");
      const bundled = `/assets/heroes/${encodeURIComponent((section.hero_name ?? section.title).replaceAll(" ", "_"))}.png`;
      expect([...(section.hero_image_candidates ?? []), section.hero_image_url, bundled]).toContain(source);
      await expectDecodedCandidateImage(image);
    }
    if (section.item_icon_url) {
      const image = rendered.locator(".patch-item-image");
      await expect(image).toHaveAttribute("src", section.item_icon_url);
      await expectDecodedCandidateImage(image);
    }
    if (section.kind === "objective" && section.objective_icon_url) {
      const image = rendered.locator(".patch-objective-image");
      await expect(image).toHaveAttribute("src", section.objective_icon_url);
      await expectDecodedCandidateImage(image);
    }
    await expectRenderedPatchChangeList(
      rendered.locator(":scope > .patch-change-content"),
      section.changes,
      section.change_groups ?? [],
      section.change_headings ?? [],
      section.change_lists ?? [],
      3,
      patchCandidate,
    );
    const abilities = rendered.locator(".patch-ability");
    await expect(abilities).toHaveCount(section.abilities.length);
    for (const [abilityIndex, ability] of section.abilities.entries()) {
      const card = abilities.nth(abilityIndex);
      await expect(card.getByRole("heading", { level: 3 })).toHaveText(ability.display_name || ability.name);
      if (ability.icon_url) {
        const image = card.locator(".patch-ability-icon");
        await expect(image).toHaveAttribute("src", ability.icon_url);
        await expectDecodedCandidateImage(image);
      } else {
        await expect(card.locator(".patch-ability-icon, .patch-ability-icon-fallback")).toHaveCount(1);
      }
      if (section.kind === "hero" && section.hero_presentation_kind === "introduction" && ability.description?.trim()) {
        await expect(card.locator(".patch-ability-description")).toHaveText(ability.description);
      } else {
        await expect(card.locator(".patch-ability-description")).toHaveCount(0);
      }
      if (ability.presentation_kind !== "introduction" && ability.presentation_kind !== "replacement") {
        await expect(card.locator(".patch-ability-description, .patch-ability-stats")).toHaveCount(0);
      } else {
        const stats = ability.stats ?? [];
        await expect(card.locator(".patch-ability-stat")).toHaveCount(stats.length);
        for (const [statIndex, stat] of stats.entries()) {
          const row = card.locator(".patch-ability-stat").nth(statIndex);
          await expect(row.locator("dt")).toContainText(stat.label);
          await expect(row.locator("dd")).toHaveText(stat.value);
        }
        if (ability.stats_pending) await expect(card.locator(".patch-ability-stats-pending")).toBeVisible();
        else await expect(card.locator(".patch-ability-stats-pending")).toHaveCount(0);
      }
      await expectRenderedPatchChangeList(
        card.locator(":scope > .patch-change-content"),
        ability.changes,
        ability.change_groups ?? [],
        ability.change_headings ?? [],
        ability.change_lists ?? [],
        4,
        patchCandidate,
      );
    }
  }
  await assertNoOverflow(page);
}

function projectContextOptions(testInfo: TestInfo): BrowserContextOptions {
  const use = testInfo.project.use as Record<string, unknown>;
  const keys = ["viewport", "screen", "userAgent", "deviceScaleFactor", "isMobile", "hasTouch", "locale", "colorScheme", "timezoneId"] as const;
  const deviceOptions: Record<string, unknown> = {};
  for (const key of keys) {
    if (key in use) deviceOptions[key] = use[key];
  }
  return { ...deviceOptions, ignoreHTTPSErrors: false, baseURL: origin } as BrowserContextOptions;
}

function loadSessions(): SessionFixture {
  const info = fs.lstatSync(sessionPath);
  if (info.isSymbolicLink() || !info.isFile() || info.uid !== process.getuid?.() || (info.mode & 0o777) !== 0o600 || info.size > 64 * 1024) {
    throw new Error("Candidate session fixture identity is invalid.");
  }
  const data = JSON.parse(fs.readFileSync(sessionPath, "utf8")) as Record<string, unknown>;
  if (
    !exactKeys(data, ["schema_version", "marker", "source_sha", "cookie_name", "created_at", "expires_at", "sessions_by_project"])
    || data.schema_version !== 2
    || data.marker !== marker
    || data.source_sha !== sourceSha
    || data.cookie_name !== "__Host-platform_candidate_session"
    || typeof data.created_at !== "string"
    || typeof data.expires_at !== "string"
    || !data.sessions_by_project || typeof data.sessions_by_project !== "object" || Array.isArray(data.sessions_by_project)
  ) throw new Error("Candidate session fixture schema is invalid.");
  const sessionsByProject = data.sessions_by_project as Record<string, unknown>;
  if (!exactKeys(sessionsByProject, [...candidateProjectNames])) throw new Error("Candidate session project set is incomplete.");
  const allTokens: unknown[] = [];
  for (const project of candidateProjectNames) {
    const sessions = sessionsByProject[project];
    if (!sessions || typeof sessions !== "object" || Array.isArray(sessions)) throw new Error("Candidate session roles are incomplete.");
    const projectSessions = sessions as Record<string, unknown>;
    if (!exactKeys(projectSessions, ["organizer", "player", "roster"]) || !Array.isArray(projectSessions.roster) || projectSessions.roster.length !== 12) {
      throw new Error("Candidate session roles are incomplete.");
    }
    allTokens.push(projectSessions.organizer, projectSessions.player, ...projectSessions.roster);
  }
  if (allTokens.some((token) => typeof token !== "string" || !/^[A-Za-z0-9_-]{64,128}$/u.test(token))) {
    throw new Error("Candidate session role token is malformed.");
  }
  if (new Set(allTokens).size !== allTokens.length) throw new Error("Candidate project sessions must be isolated.");
  const created = Date.parse(data.created_at);
  const expires = Date.parse(data.expires_at);
  const now = Date.now();
  const fixtureLifetime = expires - created;
  if (
    !Number.isFinite(created)
    || !Number.isFinite(expires)
    || created > now + 60_000
    || created < now - 45 * 60_000
    || expires < now + 5 * 60_000
    || fixtureLifetime <= 0
    || fixtureLifetime > 45 * 60_000
  ) {
    throw new Error("Candidate session lifetime is invalid.");
  }
  return data as unknown as SessionFixture;
}

function readPublicFixtures(): { manifest: PublicFixtureManifest; index: { patches: Array<{ id: string; published_at?: string }> }; details: PublicPatch[]; images: Map<string, Buffer>; manifestSha256: string } {
  const manifestInfo = fs.lstatSync(publicManifestFile);
  const fixtureInfo = fs.lstatSync(publicFixtureDir);
  if (
    manifestInfo.isSymbolicLink()
    || !manifestInfo.isFile()
    || manifestInfo.uid !== process.getuid?.()
    || (manifestInfo.mode & 0o777) !== 0o600
    || fixtureInfo.isSymbolicLink()
    || !fixtureInfo.isDirectory()
    || fixtureInfo.uid !== process.getuid?.()
    || (fixtureInfo.mode & 0o777) !== 0o700
  ) throw new Error("Candidate public fixture identity is invalid.");
  const manifestBytes = fs.readFileSync(publicManifestFile);
  const manifestValue = JSON.parse(manifestBytes.toString("utf8")) as Record<string, unknown>;
  if (
    !exactKeys(manifestValue, ["schema_version", "kind", "expected_source_sha", "run_id", "source_id", "patch_index_sha256", "patch_details", "image_probes", "payload_tree_sha256"])
    || manifestValue.schema_version !== 1
    || manifestValue.kind !== "platform-candidate-public-patch-fixture"
    || manifestValue.expected_source_sha !== sourceSha
    || manifestValue.run_id !== marker
    || manifestValue.source_id !== "https://old-sparky.com/api/v1/content/patch-index"
    || !/^[a-f0-9]{64}$/u.test(String(manifestValue.patch_index_sha256))
    || !/^[a-f0-9]{64}$/u.test(String(manifestValue.payload_tree_sha256))
    || !Array.isArray(manifestValue.patch_details)
    || manifestValue.patch_details.length !== 4
    || !Array.isArray(manifestValue.image_probes)
    || manifestValue.image_probes.length !== 2
  ) throw new Error("Candidate public fixture manifest schema is invalid.");
  const manifest = manifestValue as unknown as PublicFixtureManifest;
  const fixturePath = (relative: string, digest: string, maximum: number): Buffer => {
    if (path.isAbsolute(relative) || relative.split(/[\\/]/u).some((part) => part === ".." || !part)) throw new Error("Candidate public fixture member path is invalid.");
    const root = fs.realpathSync(publicFixtureDir);
    const target = path.join(root, relative);
    const info = fs.lstatSync(target);
    if (info.isSymbolicLink() || !info.isFile() || info.uid !== process.getuid?.() || (info.mode & 0o777) !== 0o600 || info.size > maximum) throw new Error("Candidate public fixture member identity is invalid.");
    const resolved = fs.realpathSync(target);
    if (!resolved.startsWith(`${root}${path.sep}`)) throw new Error("Candidate public fixture member escaped its root.");
    const bytes = fs.readFileSync(resolved);
    if (createHash("sha256").update(bytes).digest("hex") !== digest) throw new Error("Candidate public fixture member digest mismatch.");
    return bytes;
  };
  const indexBytes = fixturePath("patch-index.json", manifest.patch_index_sha256, 1024 * 1024);
  const index = JSON.parse(indexBytes.toString("utf8")) as { patches: Array<{ id: string; published_at?: string }> };
  if (!index || !Array.isArray(index.patches) || index.patches.length < 4) throw new Error("Candidate public patch index is invalid.");
  const details: PublicPatch[] = manifest.patch_details.map((entry) => {
    if (!/^\d{1,32}$/u.test(entry.id) || entry.path !== `patch-details/${entry.id}.json`) throw new Error("Candidate public patch ID binding is invalid.");
    const value = JSON.parse(fixturePath(entry.path, entry.sha256, 2 * 1024 * 1024).toString("utf8")) as PublicPatch;
    if (value.id !== entry.id || !Array.isArray(value.sections) || typeof value.content !== "string") throw new Error("Candidate public patch detail identity is invalid.");
    return value;
  });
  if (index.patches.slice(0, 4).map((entry) => entry.id).join("\0") !== manifest.patch_details.map((entry) => entry.id).join("\0")) throw new Error("Candidate patch detail list does not match index order.");
  const images = new Map<string, Buffer>();
  manifest.image_probes.forEach((entry, indexValue) => {
    const expectedUrls = [
      "https://assets-bucket.deadlock-api.com/assets-api-res/icons/minimap/soul_jar_marker_psd.png",
      "https://assets-bucket.deadlock-api.com/assets-api-res/icons/minimap/minimap_icon_koth.png",
    ];
    if (entry.url !== expectedUrls[indexValue] || entry.path !== `images/probe-${indexValue + 1}.png` || entry.content_type !== "image/png") throw new Error("Candidate icon probe source binding is invalid.");
    const bytes = fixturePath(entry.path, entry.sha256, 2 * 1024 * 1024);
    if (bytes.byteLength !== entry.byte_length || !bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) throw new Error("Candidate icon probe bytes are invalid.");
    images.set(entry.url, bytes);
  });
  const treeFiles = [
    { path: "patch-index.json", sha256: manifest.patch_index_sha256 },
    ...manifest.patch_details.map(({ path: filePath, sha256 }) => ({ path: filePath, sha256 })),
    ...manifest.image_probes.map(({ path: filePath, sha256 }) => ({ path: filePath, sha256 })),
  ].sort((left, right) => left.path.localeCompare(right.path));
  if (createHash("sha256").update(JSON.stringify({ files: treeFiles })).digest("hex") !== manifest.payload_tree_sha256) throw new Error("Candidate public fixture tree digest mismatch.");
  return {
    manifest,
    index,
    details,
    images,
    manifestSha256: createHash("sha256").update(manifestBytes).digest("hex"),
  };
}

async function attachPolicy(context: BrowserContext, testInfo: TestInfo): Promise<RequestEvidence> {
  const engine: CandidateRequestEngine = testInfo.project.name === "iphone-13-webkit" ? "webkit" : "chromium";
  const evidence: RequestEvidence = {
    contextClosed: false,
    externalOrigins: new Set(),
    blockedExternalRequests: new WeakSet(),
    failedLocalRequests: new Set(),
    pendingPageImageRequests: new Map(),
    requestedPageImageUrls: new Map(),
    pageByImageRequest: new WeakMap(),
    pageImageRequestMetadata: new WeakMap(),
    activePageImageNavigation: new WeakMap(),
    pageImageFailures: new Map(),
    pageImageFailureCounts: new Map(),
    pageImageFailuresTruncated: new Map(),
    activeDeparturesByPage: new WeakMap(),
    activeDepartureScopes: new Set(),
    requestDiagnosticMetadata: new WeakMap(),
    responseHeadersByRequest: new WeakSet(),
    inFlightRequestsByPage: new Map(),
    rscRequestLedgerOverflowByPage: new Set(),
    requestLedgerWaitersByPage: new Map(),
    activeRscDrainByPage: new WeakMap(),
    nextDepartureId: 0,
    cspProbeRoutes: {
      image: { hit_count: 0, abort_count: 0 },
      fetch: { hit_count: 0, abort_count: 0 },
    },
    policyRequestFailureCount: 0,
    policyRequestFailures: new Map(),
    policyRequestFailuresTruncated: false,
    tournamentListRscFailureCount: 0,
    tournamentListRscFailureEventCount: 0,
    tournamentListRscExpectedCancellationCount: 0,
    tournamentListRscCapturedDrainFailureCount: 0,
    tournamentListRscOutsideDrainFailureCount: 0,
    tournamentListRscFailuresTruncated: false,
    tournamentListRscFailureDiagnosticEmitted: false,
    requestFailureDiagnosticEmitted: false,
    requestCancellationTracker: candidateRequestCancellation.createCandidateRequestCancellationTracker(origin),
    engine,
    project: candidateProjectNames.has(testInfo.project.name) ? testInfo.project.name : "other",
    journey: testInfo.title,
    pageErrors: 0,
    consoleErrors: 0,
    cspViolations: 0,
    pageErrorGroups: new Map(),
    pageErrorDetailGroups: new Map(),
    pageErrorFailureDetail: null,
    pageErrorLocations: new WeakMap(),
    consoleErrorGroups: new Map(),
    pageErrorsTruncated: false,
    consoleErrorsTruncated: false,
    browserNon2xxResponses: [],
    browserNon2xxResponsesTruncated: false,
    policyStateDiagnosticEmitted: false,
    pageErrorRequests: [],
    pageErrorRequestsByRequest: new WeakMap(),
    pageErrorRequestsTruncated: false,
    nextPageErrorRequestOrdinal: 0,
  };
  evidenceByContext.set(context, evidence);
  context.on("response", (response) => {
    const status = safeHttpStatus(response.status());
    const request = response.request();
    evidence.responseHeadersByRequest.add(request);
    recordCandidatePageErrorRequestResponse(evidence, request, status);
    if (typeof status === "number" && status >= 200 && status < 300) return;
    if (evidence.browserNon2xxResponses.length >= 64) {
      evidence.browserNon2xxResponsesTruncated = true;
      return;
    }
    const route_key = candidateBrowserResponseRoute(request);
    let location: string | null = null;
    try { location = response.headers().location ?? null; } catch { /* an unavailable location is never approved */ }
    let redirectedFrom = true;
    try { redirectedFrom = request.redirectedFrom() !== null; } catch { /* fail closed */ }
    let responsePage: Page | null = null;
    try { responsePage = request.frame().page(); } catch { /* non-document response */ }
    evidence.browserNon2xxResponses.push({
      page: responsePage,
      response,
      route_key,
      status,
      resource_type: candidateRequestResourceType(request),
      method: request.method(),
      is_navigation: request.isNavigationRequest(),
      same_origin_bundle_target: candidateAdminDenial.isApprovedSameOriginBundledGameAssetRedirect({
        routeKey: route_key,
        sourceUrl: request.url(),
        location,
        rankAssetVersion: DEADLOCK_RANK_ASSET_VERSION,
        requestOrigin: origin,
        method: request.method(),
        resourceType: request.resourceType(),
        isNavigation: request.isNavigationRequest(),
        status,
        redirectedFrom,
      }),
    });
  });
  await context.addInitScript(() => {
    (window as unknown as { __candidateCspViolations: CspEvidence[] }).__candidateCspViolations = [];
    window.addEventListener("securitypolicyviolation", (event) => {
      const target = window as unknown as { __candidateCspViolations: CspEvidence[] };
      target.__candidateCspViolations.push({
        effectiveDirective: event.effectiveDirective,
        disposition: event.disposition,
        blockedURI: event.blockedURI,
      });
    });
  });
  context.route("**/*", async (route) => {
    const request = route.request();
    let requestOrigin = "invalid";
    let requestPath = "invalid";
    try {
      const requestUrl = new URL(request.url());
      requestOrigin = requestUrl.origin;
      requestPath = requestUrl.pathname;
    } catch { /* fail closed below */ }
    if (requestOrigin !== origin) {
      const probeKind: CandidateCspProbeKind | null = request.url() === candidateCspProbeImageUrl
        ? "image"
        : request.url() === candidateCspProbeFetchUrl ? "fetch" : null;
      if (probeKind) {
        evidence.cspProbeRoutes[probeKind].hit_count = Math.min(
          255,
          evidence.cspProbeRoutes[probeKind].hit_count + 1,
        );
      }
      evidence.externalOrigins.add(requestOrigin);
      evidence.blockedExternalRequests.add(request);
      recordCandidateRequestFailure(evidence, request, requestPath, "external_origin", "blocked_client");
      await route.abort("blockedbyclient");
      if (probeKind) {
        evidence.cspProbeRoutes[probeKind].abort_count = Math.min(
          255,
          evidence.cspProbeRoutes[probeKind].abort_count + 1,
        );
      }
      return;
    }
    await route.continue();
  });
  context.on("request", (request) => {
    const page = candidatePageForRequest(request);
    if (!page) return;
    try { trackCandidatePageErrorRequest(evidence, page, request); } catch { /* diagnostic metadata is optional */ }
    try { trackCandidateRequestDiagnosticStart(evidence, page, request); } catch { /* diagnostic metadata is optional */ }
    try { trackCandidatePageImageRequest(evidence, page, request); } catch { /* strict policy still owns failures */ }
    try {
      const requestHeaders = request.headers();
      const segmentPrefetch = requestHeaders["next-router-segment-prefetch"];
      const stateTree = requestHeaders["next-router-state-tree"];
      evidence.requestCancellationTracker.requestStarted(page, request, {
        url: request.url(),
        isNavigation: request.isNavigationRequest(),
        method: request.method(),
        resourceType: request.resourceType(),
        rscHeader: requestHeaders.rsc ?? null,
        prefetchTier: requestHeaders["next-router-prefetch"] ?? null,
        hasSegmentPrefetch: typeof segmentPrefetch === "string" && segmentPrefetch.length > 0,
        hasStateTree: typeof stateTree === "string" && stateTree.length > 0,
      });
    } catch {
      // Requests that cannot be bound to the exact page remain subject to the strict failure policy.
    }
  });
  context.on("requestfinished", (request) => {
    finishCandidatePageErrorRequest(evidence, request);
    finishCandidateRequestDiagnostic(evidence, request);
    finishCandidatePageImageRequest(evidence, request);
    evidence.requestCancellationTracker.requestFinished(request);
  });
  context.on("requestfailed", (request) => {
    const errorText = request.failure()?.errorText;
    recordCandidateRscDrainRequestFailure(evidence, request);
    const ownership = evidence.requestCancellationTracker.failureOwnership(request);
    recordCandidatePageErrorRequestFailure(evidence, request, errorText, ownership);
    const expectedCancellation = evidence.requestCancellationTracker.isExpectedCancellation(
      request,
      evidence.engine,
      errorText,
    );
    recordCandidateTournamentListRscFailure(evidence, request, expectedCancellation);
    if (evidence.blockedExternalRequests.has(request)) {
      recordCandidatePageImageFailure(evidence, request, ownership);
      finishCandidateRequestDiagnostic(evidence, request);
      finishCandidatePageImageRequest(evidence, request);
      evidence.requestCancellationTracker.requestFinished(request);
      return;
    }
    if (!expectedCancellation) recordCandidatePageImageFailure(evidence, request, ownership);
    finishCandidatePageImageRequest(evidence, request);
    evidence.requestCancellationTracker.requestFinished(request);
    if (expectedCancellation) {
      finishCandidateRequestDiagnostic(evidence, request);
      return;
    }
    try {
      const requestUrl = new URL(request.url());
      if (requestUrl.origin === origin) {
        recordCandidateRequestFailure(
          evidence,
          request,
          requestUrl.pathname,
          undefined,
          candidateRequestFailureCode(errorText, evidence.engine, evidence.requestCancellationTracker),
          ownership,
        );
      }
      else {
        evidence.externalOrigins.add(requestUrl.origin);
        recordCandidateRequestFailure(evidence, request, requestUrl.pathname, "external_origin", undefined, ownership);
      }
    } catch {
      recordCandidateRequestFailure(evidence, request, "invalid", undefined, undefined, ownership);
    }
    finishCandidateRequestDiagnostic(evidence, request);
  });
  context.on("close", () => {
    evidence.contextClosed = true;
    evidence.pendingPageImageRequests.clear();
    evidence.requestedPageImageUrls.clear();
    evidence.pageImageFailures.clear();
    evidence.pageImageFailureCounts.clear();
    evidence.pageImageFailuresTruncated.clear();
    evidence.inFlightRequestsByPage.clear();
    evidence.rscRequestLedgerOverflowByPage.clear();
    for (const page of [...evidence.requestLedgerWaitersByPage.keys()]) {
      signalCandidateRequestLedgerChange(evidence, page);
    }
    evidence.requestLedgerWaitersByPage.clear();
    evidence.activeDepartureScopes.clear();
    evidence.requestCancellationTracker.clearContext();
  });
  context.on("weberror", (webError) => {
    try {
      const error = webError.error();
      evidence.pageErrorLocations.set(error, candidatePolicyPageErrorLocation(webError.location()));
    } catch { /* location metadata never replaces the strict pageerror policy */ }
  });
  const boundPolicyPages = new WeakSet<Page>();
  const bindPolicyPage = (page: Page): void => {
    if (boundPolicyPages.has(page)) return;
    boundPolicyPages.add(page);
    page.on("pageerror", (error) => { recordCandidatePolicyPageError(evidence, page, error); });
    page.on("console", (message) => {
      if (message.type() === "error") recordCandidatePolicyConsoleError(evidence, message.text());
    });
  };
  context.on("page", bindPolicyPage);
  for (const page of context.pages()) bindPolicyPage(page);
  return evidence;
}

async function withCandidatePageDeparture<T>(
  page: Page,
  action: "navigation" | "page_close",
  perform: () => Promise<T>,
  checkpoint: CandidateDepartureCheckpoint = "unavailable",
): Promise<T> {
  const evidence = evidenceByContext.get(page.context());
  if (!evidence) return perform();
  const scope = evidence.requestCancellationTracker.beginOwnedAction(page, action);
  const departure: CandidatePageDepartureDiagnosticContext = {
    id: ++evidence.nextDepartureId,
    page,
    action,
    checkpoint,
    sourceFamily: candidatePolicyRouteFamilyFromPage(page),
    destinationFamily: "unknown",
    result: "active",
  };
  evidence.activeDeparturesByPage.set(page, departure);
  if (evidence.activeDepartureScopes.size < 32) evidence.activeDepartureScopes.add(departure);
  for (const request of evidence.inFlightRequestsByPage.get(page) ?? []) {
    if (evidence.requestCancellationTracker.failureOwnership(request) !== "captured_active") continue;
    const metadata = evidence.requestDiagnosticMetadata.get(request);
    if (metadata) {
      metadata.departure = departure;
      metadata.pageRelation = "same_page";
    }
  }
  let primaryFailure: unknown;
  try {
    const result = await perform();
    departure.result = "completed";
    return result;
  } catch (error) {
    departure.result = "failed";
    primaryFailure = error;
    throw error;
  } finally {
    departure.destinationFamily = candidatePolicyRouteFamilyFromPage(page);
    if (departure.result === "active") departure.result = "unavailable";
    if (evidence.activeDeparturesByPage.get(page) === departure) evidence.activeDeparturesByPage.delete(page);
    evidence.activeDepartureScopes.delete(departure);
    const ended = evidence.requestCancellationTracker.endOwnedAction(scope);
    if (!ended && primaryFailure === undefined) {
      throw new Error("Candidate request cancellation scope cleanup failed.");
    }
  }
}

async function settleCandidatePageImages(page: Page): Promise<void> {
  const evidence = evidenceByContext.get(page.context());
  if (!evidence) throw new Error("Candidate browser policy was not installed.");
  try {
    await expect.poll(
      () => evidence.pendingPageImageRequests.get(page)?.size ?? 0,
      { timeout: 15_000 },
    ).toBe(0);
  } catch (error) {
    if (evidence.policyRequestFailureCount > 0) {
      await emitCandidatePageImageStateDiagnostic(page, evidence);
      emitCandidateRequestFailureDiagnostic(evidence);
    }
    throw error;
  }
  if (evidence.policyRequestFailureCount > 0) {
    await emitCandidatePageImageStateDiagnostic(page, evidence);
    emitCandidateRequestFailureDiagnostic(evidence);
    expect(evidence.policyRequestFailureCount).toBe(0);
  }
  const requestedUrls = [...(evidence.requestedPageImageUrls.get(page) ?? [])];
  if (!page.isClosed()) {
    try {
      await expect.poll(async () => page.evaluate(async (capturedUrls) => {
        const requested = new Set(capturedUrls);
        const images = [...document.images].filter((image) => {
          const source = image.currentSrc;
          if (!source) return false;
          try {
            if (new URL(source, location.href).origin !== location.origin) return false;
          } catch {
            return false;
          }
          return requested.has(source) || image.loading !== "lazy";
        });
        const decoded = await Promise.all(images.map(async (image) => {
          const selectedSource = image.currentSrc;
          try {
            const decodedWithinBound = await Promise.race([
              image.decode().then(() => true, () => false),
              new Promise<boolean>((resolve) => setTimeout(() => resolve(false), 10_000)),
            ]);
            return decodedWithinBound
              && image.currentSrc === selectedSource
              && image.complete
              && image.naturalWidth > 0
              && image.naturalHeight > 0;
          } catch {
            return false;
          }
        }));
        return decoded.every(Boolean);
      }, requestedUrls), { timeout: 15_000 }).toBe(true);
    } catch (error) {
      if (evidence.policyRequestFailureCount > 0) {
        await emitCandidatePageImageStateDiagnostic(page, evidence);
        emitCandidateRequestFailureDiagnostic(evidence);
      }
      throw error;
    }
  }
  evidence.requestedPageImageUrls.delete(page);
  if (evidence.policyRequestFailureCount > 0) {
    await emitCandidatePageImageStateDiagnostic(page, evidence);
    emitCandidateRequestFailureDiagnostic(evidence);
    expect(evidence.policyRequestFailureCount).toBe(0);
  }
}

async function withCandidatePublicPageNavigation<T>(
  page: Page,
  checkpoint: CandidatePublicNavigationCheckpoint,
  perform: () => Promise<T>,
  prepare?: () => Promise<void>,
): Promise<T> {
  await settleCandidatePageImages(page);
  await prepare?.();
  const evidence = evidenceByContext.get(page.context());
  if (!evidence) throw new Error("Candidate browser policy was not installed.");
  const navigation: CandidatePageImageNavigation = {
    checkpoint,
    sourceUrl: safeCandidatePageUrl(page),
    destinationUrl: null,
  };
  evidence.activePageImageNavigation.set(page, navigation);
  try {
    const result = await withCandidatePageDeparture(page, "navigation", perform, checkpoint);
    navigation.destinationUrl = safeCandidatePageUrl(page);
    await settleCandidatePageImages(page);
    return result;
  } catch (error) {
    navigation.destinationUrl = safeCandidatePageUrl(page);
    if (evidence.policyRequestFailureCount > 0) {
      await emitCandidatePageImageStateDiagnostic(page, evidence);
      emitCandidateRequestFailureDiagnostic(evidence);
    }
    throw error;
  } finally {
    evidence.activePageImageNavigation.delete(page);
  }
}

function isCandidateRouteRscFetch(request: Request, pathname: string): boolean {
  try {
    const requestUrl = new URL(request.url());
    return requestUrl.pathname === pathname
      && isCandidateSameOriginRscFetch(request);
  } catch {
    return false;
  }
}

function recordCandidateTournamentListRscFailure(
  evidence: RequestEvidence,
  request: Request,
  expectedCancellation: boolean,
): void {
  if (!isCandidateRouteRscFetch(request, "/tournaments")) return;
  if (evidence.tournamentListRscFailureEventCount >= 512) {
    evidence.tournamentListRscFailuresTruncated = true;
    return;
  }
  evidence.tournamentListRscFailureEventCount += 1;

  const metadata = evidence.requestDiagnosticMetadata.get(request);
  const requestPage = metadata?.requestPage;
  const activeDrain = requestPage ? evidence.activeRscDrainByPage.get(requestPage) : undefined;
  const capturedInStrictDrain = activeDrain?.pendingSnapshotRequests?.has(request) === true;
  if (expectedCancellation && requestPage && !capturedInStrictDrain) {
    evidence.tournamentListRscExpectedCancellationCount += 1;
    return;
  }

  if (evidence.tournamentListRscFailureCount >= 512) {
    evidence.tournamentListRscFailuresTruncated = true;
    return;
  }
  evidence.tournamentListRscFailureCount += 1;
  if (!evidence.firstTournamentListRscFailure) {
    const first: NonNullable<RequestEvidence["firstTournamentListRscFailure"]> = {
      started: metadata?.tournamentLinkStart ?? "unavailable",
      failed: requestPage ? evidence.activeDeparturesByPage.get(requestPage)?.tournamentLinkPhase ?? "unavailable" : "unavailable",
      flight: "unavailable",
    };
    try {
      const headers = request.headers();
      first.flight = headers["next-router-prefetch"] || headers["next-router-segment-prefetch"]
        ? "prefetch_marked"
        : headers.rsc === "1" && headers["next-router-state-tree"] ? "unmarked_tree" : "other_rsc";
    } catch { /* Missing diagnostic metadata cannot change strict failure handling. */ }
    evidence.firstTournamentListRscFailure = first;
  }
  if (capturedInStrictDrain) {
    evidence.tournamentListRscCapturedDrainFailureCount += 1;
  } else {
    evidence.tournamentListRscOutsideDrainFailureCount += 1;
  }
}

function emitCandidateTournamentListRscFailureDiagnostic(evidence: RequestEvidence): void {
  if (evidence.tournamentListRscFailureDiagnosticEmitted) return;
  evidence.tournamentListRscFailureDiagnosticEmitted = true;
  try {
    const phase = evidence.tournamentListRscCapturedDrainFailureCount > 0
      && evidence.tournamentListRscOutsideDrainFailureCount > 0
      ? "multiple"
      : evidence.tournamentListRscCapturedDrainFailureCount > 0
        ? "captured_drain_snapshot"
        : evidence.tournamentListRscFailuresTruncated && evidence.tournamentListRscFailureCount === 0
          ? "failure_event_ledger"
          : "outside_captured_drain";
    console.info("[candidate-tournament-list-rsc-failure-diagnostic] ", JSON.stringify({
      project: evidence.project,
      journey: evidence.journey,
      phase,
      first_link_start: evidence.firstTournamentListRscFailure?.started ?? "unavailable",
      first_link_failure: evidence.firstTournamentListRscFailure?.failed ?? "unavailable",
      first_flight: evidence.firstTournamentListRscFailure?.flight ?? "unavailable",
      category: evidence.tournamentListRscFailuresTruncated
        ? "counter_saturated"
        : "unexpected_request_failure",
      failure_count: Math.min(512, evidence.tournamentListRscFailureCount),
      captured_drain_failure_count: Math.min(512, evidence.tournamentListRscCapturedDrainFailureCount),
      outside_drain_failure_count: Math.min(512, evidence.tournamentListRscOutsideDrainFailureCount),
      expected_cancellation_count: Math.min(512, evidence.tournamentListRscExpectedCancellationCount),
      policy_failure_count: Math.min(255, evidence.policyRequestFailureCount),
      truncated: evidence.tournamentListRscFailuresTruncated,
    }));
  } catch {
    // Closed diagnostics must not replace the strict request assertion.
  }
}

function assertCandidateTournamentListRscHealthy(evidence: RequestEvidence): void {
  if (evidence.tournamentListRscFailureCount > 0 || evidence.tournamentListRscFailuresTruncated) {
    emitCandidateTournamentListRscFailureDiagnostic(evidence);
    throw new Error("Candidate tournament-list RSC request failed.");
  }
}

function isCandidateSameOriginRscFetch(request: Request): boolean {
  try {
    const requestUrl = new URL(request.url());
    return requestUrl.origin === new URL(origin).origin
      && request.method() === "GET"
      && request.resourceType() === "fetch"
      && (request.headers().rsc === "1" || requestUrl.searchParams.has("_rsc"));
  } catch {
    return false;
  }
}

async function settleCandidatePendingRscFetchesBeforeNavigation(
  page: Page,
  waitForStableBrowserFrames = false,
  checkpoint: CandidateRscDrainCheckpoint = "public_content_detail_navigation",
): Promise<void> {
  const evidence = evidenceByContext.get(page.context());
  if (!evidence) throw new Error("Candidate browser policy was not installed.");
  const failuresBefore = evidence.policyRequestFailureCount;
  const startedAt = Date.now();
  const deadline = startedAt + 10_000;
  let stableEmptyFrames = 0;
  const observation: CandidateRscDrainObservation = {
    observedRequests: new Set(),
    pendingSnapshotRequests: new WeakSet(),
    readinessFramesActive: false,
    rscRequestStartedDuringReadinessFrame: false,
    initialPendingCount: 0,
    terminalCount: 0,
    requestFailureCount: 0,
  };
  const pendingRscRequests = (): Request[] => [...(evidence.inFlightRequestsByPage.get(page) ?? [])]
    .filter((request) => isCandidateSameOriginRscFetch(request));
  const abort = (
    abortKind: "request_failure" | "policy_failure" | "ledger_overflow" | "context_closed" | "timeout",
    phase: "readiness_frames" | "request_ledger" | "browser_frames",
    message: string,
  ): never => {
    emitCandidateRscDrainDiagnostic(
      evidence,
      page,
      checkpoint,
      phase,
      abortKind,
      startedAt,
      failuresBefore,
      stableEmptyFrames,
      pendingRscRequests(),
      observation,
    );
    throw new Error(message);
  };
  const emitTimeout = (phase: "readiness_frames" | "request_ledger" | "browser_frames"): never => {
    return abort("timeout", phase, "Candidate route RSC request did not settle before navigation.");
  };
  const abortIfUnsafe = (phase: "readiness_frames" | "request_ledger" | "browser_frames"): void => {
    if (evidence.contextClosed) {
      abort("context_closed", phase, "Candidate browser context closed during RSC drain.");
    }
    if (evidence.rscRequestLedgerOverflowByPage.has(page)) {
      abort("ledger_overflow", phase, "Candidate route request failed before navigation.");
    }
    if (observation.requestFailureCount > 0) {
      abort("request_failure", phase, "Candidate route request failed before navigation.");
    }
    if (evidence.policyRequestFailureCount > failuresBefore || evidence.policyRequestFailuresTruncated) {
      abort("policy_failure", phase, "Candidate route request failed before navigation.");
    }
  };
  const observeCurrentPendingRequests = (): void => {
    for (const request of pendingRscRequests()) {
      if (observation.observedRequests.has(request)) continue;
      if (observation.observedRequests.size < 512) observation.observedRequests.add(request);
      else evidence.rscRequestLedgerOverflowByPage.add(page);
    }
  };
  const waitForReadinessFrame = async (): Promise<boolean> => {
    const remaining = deadline - Date.now();
    if (remaining <= 0) emitTimeout("readiness_frames");
    const timer: { handle: ReturnType<typeof setTimeout> | undefined } = { handle: undefined };
    const timeoutMessage = "Candidate route RSC request did not settle before navigation.";
    try {
      return await Promise.race([
        page.evaluate(() => new Promise<boolean>((resolve) => {
          requestAnimationFrame(() => requestAnimationFrame(() => resolve(document.readyState === "complete")));
        })),
        new Promise<never>((_resolve, reject) => {
          timer.handle = setTimeout(() => reject(new Error(timeoutMessage)), remaining);
        }),
      ]);
    } catch (error) {
      if (error instanceof Error && error.message === timeoutMessage) emitTimeout("readiness_frames");
      if (evidence.contextClosed) {
        abort("context_closed", "readiness_frames", "Candidate browser context closed during RSC drain.");
      }
      emitCandidateRscDrainDiagnostic(
        evidence,
        page,
        checkpoint,
        "readiness_frames",
        "frame_error",
        startedAt,
        failuresBefore,
        stableEmptyFrames,
        pendingRscRequests(),
        observation,
      );
      throw error;
    } finally {
      if (timer.handle !== undefined) clearTimeout(timer.handle);
    }
  };
  evidence.activeRscDrainByPage.set(page, observation);
  try {
    // Let the already-loaded page finish a bounded rendering window before
    // taking the strict RSC snapshot. Live policy remains active throughout;
    // requests that survive this window are still members of the fatal batch.
    observeCurrentPendingRequests();
    observation.readinessFramesActive = true;
    let stableReadinessFrames = 0;
    try {
      while (stableReadinessFrames < 2) {
        abortIfUnsafe("readiness_frames");
        observation.rscRequestStartedDuringReadinessFrame = false;
        const documentReady = await waitForReadinessFrame();
        observeCurrentPendingRequests();
        abortIfUnsafe("readiness_frames");
        if (documentReady && !observation.rscRequestStartedDuringReadinessFrame) {
          stableReadinessFrames += 1;
        } else {
          stableReadinessFrames = 0;
        }
      }
    } finally {
      observation.readinessFramesActive = false;
    }

    while (true) {
      abortIfUnsafe("request_ledger");
      const pending = pendingRscRequests();
      for (const request of pending) {
        if (observation.observedRequests.size < 512) observation.observedRequests.add(request);
        observation.pendingSnapshotRequests.add(request);
      }
      if (pending.length > 0) {
        if (observation.initialPendingCount === 0) observation.initialPendingCount = pending.length;
        stableEmptyFrames = 0;
        const remaining = deadline - Date.now();
        if (remaining <= 0) emitTimeout("request_ledger");
        const changed = await waitForCandidateRequestLedgerChange(
          evidence,
          page,
          () => observation.requestFailureCount === 0
            && evidence.policyRequestFailureCount <= failuresBefore
            && !evidence.policyRequestFailuresTruncated
            && !evidence.contextClosed
            && !evidence.rscRequestLedgerOverflowByPage.has(page)
            && pending.some((request) => evidence.inFlightRequestsByPage.get(page)?.has(request)),
          remaining,
        );
        if (!changed) emitTimeout("request_ledger");
        continue;
      }

      if (!waitForStableBrowserFrames) return;
      const remaining = deadline - Date.now();
      if (remaining <= 0) emitTimeout("browser_frames");
      const timer: { handle: ReturnType<typeof setTimeout> | undefined } = { handle: undefined };
      try {
        await Promise.race([
          page.evaluate(() => new Promise<void>((resolve) => {
            requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
          })),
          new Promise<never>((_resolve, reject) => {
            timer.handle = setTimeout(() => reject(new Error("Candidate route RSC request did not settle before navigation.")), remaining);
          }),
        ]);
      } catch (error) {
        if (error instanceof Error && error.message === "Candidate route RSC request did not settle before navigation.") {
          emitTimeout("browser_frames");
        }
        if (evidence.contextClosed) {
          abort("context_closed", "browser_frames", "Candidate browser context closed during RSC drain.");
        }
        emitCandidateRscDrainDiagnostic(
          evidence,
          page,
          checkpoint,
          "browser_frames",
          "frame_error",
          startedAt,
          failuresBefore,
          stableEmptyFrames,
          pendingRscRequests(),
          observation,
        );
        throw error;
      } finally {
        if (timer.handle !== undefined) clearTimeout(timer.handle);
      }
      abortIfUnsafe("browser_frames");
      if (pendingRscRequests().length > 0) {
        stableEmptyFrames = 0;
        continue;
      }
      stableEmptyFrames += 1;
      if (stableEmptyFrames >= 2) return;
    }
  } finally {
    if (evidence.activeRscDrainByPage.get(page) === observation) {
      evidence.activeRscDrainByPage.delete(page);
    }
  }
}

async function settleCandidateContextRscFetchesBeforeNavigation(
  context: BrowserContext,
  checkpoint: CandidateRscDrainCheckpoint,
): Promise<void> {
  for (const activePage of context.pages()) {
    if (activePage.isClosed()) continue;
    await settleCandidatePendingRscFetchesBeforeNavigation(activePage, true, checkpoint);
  }
}

function emitCandidateRscDrainDiagnostic(
  evidence: RequestEvidence,
  page: Page,
  checkpoint: CandidateRscDrainCheckpoint,
  phase: "readiness_frames" | "request_ledger" | "browser_frames",
  abortKind: "request_failure" | "policy_failure" | "ledger_overflow" | "context_closed" | "timeout" | "frame_error",
  startedAt: number,
  failuresBefore: number,
  stableEmptyFrames: number,
  pending: Request[],
  observation: CandidateRscDrainObservation,
): void {
  if (!candidateProjectNames.has(evidence.project)
    || !candidatePublicPolicyStateJourneys.has(evidence.journey)) return;
  const currentPending = new Set(pending);
  const observed = [...observation.observedRequests];
  const responseHeadersReceivedCount = observed.filter((request) => evidence.responseHeadersByRequest.has(request)).length;
  const bodyPendingCount = observed.filter((request) => (
    currentPending.has(request) && evidence.responseHeadersByRequest.has(request)
  )).length;
  const prefetchHintCount = observed.filter((request) => (
    evidence.requestDiagnosticMetadata.get(request)?.prefetchHint === true
  )).length;
  const payload = {
    project: evidence.project,
    browser: evidence.engine,
    journey: evidence.journey,
    checkpoint,
    phase,
    abort_kind: abortKind,
    timeout_ms: 10_000,
    elapsed_ms: Math.min(10_000, Math.max(0, Date.now() - startedAt)),
    initial_pending_count: Math.min(512, observation.initialPendingCount),
    current_pending_count: Math.min(512, pending.length),
    observed_request_count: Math.min(512, observed.length),
    response_headers_received_count: Math.min(512, responseHeadersReceivedCount),
    body_pending_count: Math.min(512, bodyPendingCount),
    prefetch_hint_count: Math.min(512, prefetchHintCount),
    terminal_event_count: Math.min(512, observation.terminalCount),
    request_failure_count: Math.min(512, observation.requestFailureCount),
    policy_failure_count: Math.min(255, Math.max(0, evidence.policyRequestFailureCount - failuresBefore)),
    policy_failures_truncated: evidence.policyRequestFailuresTruncated,
    ledger_overflow: evidence.rscRequestLedgerOverflowByPage.has(page),
    stable_empty_frames: Math.min(2, stableEmptyFrames),
  };
  try {
    console.info("[candidate-rsc-drain-diagnostic] ", JSON.stringify(payload));
  } catch {
    // Diagnostics must not replace the strict request completion and timeout policy.
  }
}

async function assertPolicy(context: BrowserContext): Promise<void> {
  const evidence = evidenceByContext.get(context);
  if (!evidence) throw new Error("Candidate browser policy was not installed.");
  for (const page of context.pages()) {
    if (!page.isClosed()) {
      evidence.cspViolations += await page.evaluate(() => (
        (window as unknown as { __candidateCspViolations?: CspEvidence[] }).__candidateCspViolations?.length ?? 0
      ));
    }
  }
  if (evidence.externalOrigins.size > 0 || evidence.failedLocalRequests.size > 0) {
    emitCandidateRequestFailureDiagnostic(evidence);
  }
  if (
    evidence.externalOrigins.size > 0
    || evidence.failedLocalRequests.size > 0
    || evidence.pageErrors > 0
    || evidence.consoleErrors > 0
    || evidence.cspViolations > 0
  ) {
    emitCandidatePolicyStateDiagnostic(evidence);
  }
  expect(evidence.externalOrigins.size).toBe(0);
  expect(evidence.failedLocalRequests.size).toBe(0);
  expect(evidence.pageErrors).toBe(0);
  expect(evidence.consoleErrors).toBe(0);
  expect(evidence.cspViolations).toBe(0);
}

function emitCandidateLifecycleDiagnostic(
  testInfo: TestInfo,
  phase: CandidateLifecyclePhase,
  primaryFailurePresent: boolean,
  logoutFailureCount: number,
  policyFailureCount: number,
  closeFailureCount: number,
): void {
  if (!logoutFailureCount && !policyFailureCount && !closeFailureCount) return;
  try {
    console.info("[candidate-lifecycle-diagnostic]", JSON.stringify({
      project: testInfo.project.name,
      journey: testInfo.title,
      phase,
      primary_failure_present: primaryFailurePresent,
      logout_failure_count: Math.min(255, logoutFailureCount),
      policy_failure_count: Math.min(255, policyFailureCount),
      close_failure_count: Math.min(255, closeFailureCount),
    }));
  } catch {
    // Diagnostics must not replace the primary journey or cleanup failure.
  }
}

async function contextWithSession(browser: Browser, token: string, cookieName: string, testInfo: TestInfo): Promise<BrowserContext> {
  const context = await browser.newContext(projectContextOptions(testInfo));
  try {
    await attachPolicy(context, testInfo);
    await context.addCookies([{
      name: cookieName,
      value: token,
      url: origin,
      httpOnly: true,
      secure: true,
      sameSite: "Lax",
      expires: Math.floor(Date.parse(loadSessions().expires_at) / 1000),
    }]);
    const sessionCookiePresentBeforeGet = (await context.cookies(origin)).some((cookie) => cookie.name === cookieName);
    const response = await context.request.get(`${origin}/api/v1/auth/session`);
    const sessionStatus = response.status();
    if (sessionStatus !== 200) {
      let explicitCookieControlStatus: number | "unavailable" = "unavailable";
      let controlContext: APIRequestContext | undefined;
      try {
        controlContext = await request.newContext({
          extraHTTPHeaders: { Cookie: `${cookieName}=${token}` },
          ignoreHTTPSErrors: false,
          timeout: 5_000,
        });
        const controlResponse = await controlContext.get(`${origin}/api/v1/auth/session`, {
          maxRedirects: 0,
          timeout: 5_000,
        });
        const safeControlStatus = safeHttpStatus(controlResponse.status());
        explicitCookieControlStatus = typeof safeControlStatus === "number" ? safeControlStatus : "unavailable";
      } catch {
        explicitCookieControlStatus = "unavailable";
      } finally {
        await controlContext?.dispose().catch(() => undefined);
      }
      console.info("[candidate-auth-diagnostic]", JSON.stringify({
        project: candidateProjectNames.has(testInfo.project.name) ? testInfo.project.name : "other",
        session_cookie_present_before_get: sessionCookiePresentBeforeGet,
        session_status: safeHttpStatus(sessionStatus),
        session_status_bucket: safeHttpStatusBucket(sessionStatus),
        explicit_cookie_control_status: explicitCookieControlStatus,
        explicit_cookie_control_status_bucket: typeof explicitCookieControlStatus === "number"
          ? safeHttpStatusBucket(explicitCookieControlStatus)
          : "unavailable",
      }));
    }
    expect(sessionStatus).toBe(200);
    const sessionUser = await response.json() as { id?: unknown };
    expect(typeof sessionUser.id).toBe("string");
    sessionUserIdByContext.set(context, sessionUser.id as string);
    return context;
  } catch (error) {
    const closeResults = await Promise.allSettled([Promise.resolve().then(() => context.close())]);
    emitCandidateLifecycleDiagnostic(
      testInfo,
      "session_context_init",
      true,
      0,
      0,
      closeResults.filter((result) => result.status === "rejected").length,
    );
    throw error;
  }
}

function sessionUserId(context: BrowserContext): string {
  const userId = sessionUserIdByContext.get(context);
  if (!userId) throw new Error("Candidate authenticated user identity was unavailable.");
  return userId;
}

function candidateWorkflowCleanupStatus(status: number): number | "unavailable" {
  const safeStatus = safeHttpStatus(status);
  return typeof safeStatus === "number" ? safeStatus : "unavailable";
}

async function csrf(
  context: BrowserContext,
  cleanupTrace?: CandidateWorkflowCleanupTrace,
  forceFresh = false,
): Promise<string> {
  const cached = csrfByContext.get(context);
  if (cached && !forceFresh) return cached;
  const response = await context.request.get(`${origin}/api/v1/auth/csrf`);
  const actualStatus = response.status();
  if (cleanupTrace) cleanupTrace.actual_status = candidateWorkflowCleanupStatus(actualStatus);
  expect(actualStatus).toBe(200);
  const payload = await response.json() as { csrf_token?: unknown };
  expect(typeof payload.csrf_token).toBe("string");
  csrfByContext.set(context, payload.csrf_token as string);
  return payload.csrf_token as string;
}

async function apiJson<T>(
  context: BrowserContext,
  method: "GET" | "POST" | "PATCH",
  route: string,
  data?: unknown,
  expectedStatus = 200,
  operation?: CandidateApiOperation,
): Promise<T> {
  const workflowTrace = workflowApiTraceByContext.get(context);
  if (workflowTrace && operation) {
    workflowTrace.operation = operation;
    workflowTrace.stage = method === "GET" ? "request" : "csrf";
    workflowTrace.expectedStatus = safeHttpStatus(expectedStatus) === "invalid" ? "unavailable" : expectedStatus;
    workflowTrace.actualStatus = "unavailable";
  } else if (workflowTrace) {
    clearCandidateWorkflowApiTrace(workflowTrace);
  }
  const headers: Record<string, string> = {};
  if (method !== "GET") {
    headers.Origin = origin;
    headers["X-CSRF-Token"] = await csrf(context);
  }
  if (workflowTrace && operation) workflowTrace.stage = "request";
  const response = await context.request.fetch(`${origin}/api/v1${route}`, { method, data, headers });
  const actualStatus = response.status();
  if (workflowTrace && operation) {
    workflowTrace.actualStatus = safeHttpStatus(actualStatus) === "invalid" ? "unavailable" : actualStatus;
    workflowTrace.stage = "status";
  }
  if (actualStatus !== expectedStatus && operation) {
    emitCandidateApiStatusDiagnostic(context, operation, expectedStatus, actualStatus);
  }
  expect(actualStatus).toBe(expectedStatus);
  if (workflowTrace && operation) workflowTrace.stage = "json";
  const payload = await response.json() as T;
  if (workflowTrace) clearCandidateWorkflowApiTrace(workflowTrace);
  return payload;
}

async function ensureCandidatePublicTournament(
  context: BrowserContext,
  identity: { name: string; description: string },
  organizerUserId: string,
): Promise<string> {
  const query = new URLSearchParams({ search: identity.name, limit: "100" });
  const catalogResponse = await context.request.get(`${origin}/api/v1/tournaments?${query.toString()}`);
  expect(catalogResponse.status()).toBe(200);
  const headers = catalogResponse.headers();
  expect(headers["x-has-more"]).toBe("false");
  expect(headers["x-next-cursor"]).toBeUndefined();
  const catalogPayload = await catalogResponse.json() as unknown;
  expect(Array.isArray(catalogPayload)).toBe(true);
  const catalog = catalogPayload as CandidatePublicTournamentRecord[];
  const exactMatches = catalog.filter((item) => item.name === identity.name);
  expect(exactMatches.length).toBeLessThanOrEqual(1);

  if (exactMatches.length === 1) {
    const summary = exactMatches[0]!;
    expect(summary.slug).toMatch(/^[a-z0-9][a-z0-9-]*$/u);
    expect(summary.organizer_user_id).toBe(organizerUserId);
    expect(summary.visibility).toBe("public");
    expect(summary.format_slug).toBe("solo");
    expect(["registration_closed", "registration_open"]).toContain(summary.status);

    const tournament = await apiJson<CandidatePublicTournamentRecord>(
      context,
      "GET",
      `/tournaments/${encodeURIComponent(summary.slug)}`,
    );
    expect(tournament.slug).toBe(summary.slug);
    expect(tournament.name).toBe(identity.name);
    expect(tournament.description).toBe(identity.description);
    expect(tournament.organizer_user_id).toBe(organizerUserId);
    expect(tournament.visibility).toBe("public");
    expect(tournament.format_slug).toBe("solo");
    expect(["registration_closed", "registration_open"]).toContain(tournament.status);
    if (tournament.status === "registration_closed") {
      await apiJson(context, "PATCH", `/tournaments/${encodeURIComponent(tournament.slug)}/status`, {
        status: "registration_open",
      });
    }
    return tournament.slug;
  }

  const created = await apiJson<CandidatePublicTournamentRecord>(context, "POST", "/tournaments", {
    name: identity.name,
    description: identity.description,
    visibility: "public",
    format_slug: "solo",
    allowed_ranks: ["Eternus", "Ascendant", "Phantom", "Oracle", "Emissary", "Ritualist"],
    max_participants: 14,
    match_format: "bo1",
    final_format: "bo1",
    teams_count: 2,
  }, 201);
  expect(created.slug).toMatch(/^[a-z0-9][a-z0-9-]*$/u);
  expect(created.name).toBe(identity.name);
  expect(created.description).toBe(identity.description);
  expect(created.organizer_user_id).toBe(organizerUserId);
  expect(created.visibility).toBe("public");
  expect(created.format_slug).toBe("solo");
  expect(["registration_closed", "registration_open"]).toContain(created.status);
  if (created.status === "registration_closed") {
    await apiJson(context, "PATCH", `/tournaments/${encodeURIComponent(created.slug)}/status`, {
      status: "registration_open",
    });
  }
  return created.slug;
}

async function assertNoOverflow(page: Page): Promise<void> {
  expect(await page.evaluate(() => Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth))).toBeLessThanOrEqual(2);
}

async function logout(
  context: BrowserContext,
  cleanupFailures?: CandidateWorkflowCleanupFailure[],
): Promise<void> {
  const trace: CandidateWorkflowCleanupTrace = {
    stage: "csrf",
    expected_status: 200,
    actual_status: "unavailable",
  };
  try {
    const token = await csrf(context, trace, true);
    trace.stage = "logout_request";
    trace.expected_status = 204;
    trace.actual_status = "unavailable";
    const response = await context.request.post(`${origin}/api/v1/auth/logout`, {
      headers: { Origin: origin, "X-CSRF-Token": token },
    });
    trace.stage = "logout_status";
    const logoutStatus = response.status();
    trace.actual_status = candidateWorkflowCleanupStatus(logoutStatus);
    expect(logoutStatus).toBe(204);

    trace.stage = "session_check_request";
    trace.expected_status = 401;
    trace.actual_status = "unavailable";
    const sessionResponse = await context.request.get(`${origin}/api/v1/auth/session`);
    trace.stage = "session_check_status";
    const sessionStatus = sessionResponse.status();
    trace.actual_status = candidateWorkflowCleanupStatus(sessionStatus);
    expect(sessionStatus).toBe(401);
  } catch (error) {
    try {
      const role = workflowCleanupRoleByContext.get(context);
      if (cleanupFailures && role) {
        cleanupFailures.push({
          role,
          ...trace,
          error_class: candidateWorkflowCleanupErrorClass(error),
        });
      }
    } catch { /* diagnostics must not replace the original logout failure */ }
    throw error;
  }
}

test("candidate:artifact-identity", async ({ browser }, testInfo) => {
  const context = await browser.newContext(projectContextOptions(testInfo));
  await attachPolicy(context, testInfo);
  const release = JSON.parse(fs.readFileSync(identityFile, "utf8")) as Record<string, unknown>;
  const identityResponse = await context.request.get(`${origin}/_candidate/identity`);
  expect(identityResponse.status()).toBe(200);
  const identity = await identityResponse.json() as Record<string, unknown>;
  expect(exactKeys(identity, ["schema_version", "source_sha", "release_slug", "release_json_sha256", "artifact_digest"])).toBe(true);
  expect(identity.schema_version).toBe(1);
  expect(identity.source_sha).toBe(sourceSha);
  expect(identity.release_slug).toBe(release.release_slug);
  expect(identity.release_json_sha256).toBe(createHash("sha256").update(fs.readFileSync(identityFile)).digest("hex"));
  expect(identity.artifact_digest).toBe(archiveSha256);
  for (const route of ["/api/v1/health/live", "/api/v1/health/ready"]) {
    const response = await context.request.get(`${origin}${route}`);
    expect(response.status()).toBe(200);
  }
  const rootResponse = await context.request.get(`${origin}/`);
  expect(rootResponse.status()).toBe(200);
  expect(rootResponse.headers()["content-type"]).toMatch(/^text\/html/u);
  expect(rootResponse.headers()["content-security-policy"]).toContain("nonce-");
  const html = await rootResponse.text();
  const staticScript = html.match(/src="([^"]*\/_next\/static\/[^"]+\.js)"/u)?.[1];
  expect(staticScript).toBeTruthy();
  const staticBundle = await context.request.get(new URL(staticScript!, origin).toString());
  expect(staticBundle.status()).toBe(200);
  expect(staticBundle.headers()["content-type"]).toMatch(/javascript/u);
  await assertPolicy(context);
  await context.close();
});

test("candidate:anonymous-public-routes", async ({ browser }, testInfo) => {
  const sessions = loadSessions();
  const projectSessions = sessions.sessions_by_project[testInfo.project.name]!;
  const tournament = tournamentIdentity(testInfo, "public");
  const organizer = await contextWithSession(browser, projectSessions.organizer, sessions.cookie_name, testInfo);
  const publicTournamentSlug = await ensureCandidatePublicTournament(
    organizer,
    tournament,
    sessionUserId(organizer),
  );
  const anonymous = await browser.newContext(projectContextOptions(testInfo));
  const evidence = await attachPolicy(anonymous, testInfo);
  let page = await anonymous.newPage();
  const mobilePage = page;
  await page.setViewportSize({ width: 390, height: 844 });
  await withCandidatePublicPageNavigation(page, "home_mobile_navigation", () => page.goto("/"));
  await expect(page.locator(".home-flow-card")).toHaveCount(3);
  await expect(page.locator(".home-flow-card h3")).toHaveText([
    "Выбери турнир",
    "Подтверди готовность",
    "Попади в команду",
  ]);
  await expect(page.locator(".home-flow-card img")).toHaveCount(0);
  const mobileCardHeight = await page.locator(".home-flow-card").first().evaluate((card) => Math.round(card.getBoundingClientRect().height));
  expect(mobileCardHeight).toBe(94);
  const mobileNumberStyle = await page.locator(".home-flow-number").first().evaluate((element) => {
    const style = getComputedStyle(element);
    return { background: style.backgroundImage, border: style.borderTopWidth, shadow: style.boxShadow };
  });
  expect(mobileNumberStyle).toEqual({ background: "none", border: "0px", shadow: "none" });
  await assertNoOverflow(page);
  page = await anonymous.newPage();
  await page.setViewportSize({ width: 1920, height: 1080 });
  await withCandidatePublicPageNavigation(page, "home_desktop_navigation", () => page.goto("/"));
  const desktopCardHeight = await page.locator(".home-flow-card").first().evaluate((card) => Math.round(card.getBoundingClientRect().height));
  expect(desktopCardHeight).toBe(104);
  const desktopHeroGaps = await page.evaluate(() => {
    const hero = document.querySelector<HTMLElement>(".hero-wrap-home")!.getBoundingClientRect();
    const title = document.querySelector<HTMLElement>(".hero-wrap-home .hero-title")!.getBoundingClientRect();
    const subtitle = document.querySelector<HTMLElement>(".hero-wrap-home .hero-subtitle")!.getBoundingClientRect();
    const actions = document.querySelector<HTMLElement>(".hero-actions")!.getBoundingClientRect();
    return [title.top - hero.top, actions.top - subtitle.bottom, hero.bottom - actions.bottom];
  });
  expect(Math.max(...desktopHeroGaps) - Math.min(...desktopHeroGaps)).toBeLessThanOrEqual(1);
  await assertNoOverflow(page);
  await withCandidatePublicPageNavigation(page, "tournament_list_navigation", () => page.goto("/tournaments"), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation"));
  const card = page.getByTestId("tournament-card").filter({ hasText: tournament.name });
  await expect(card).toBeVisible();
  await expect.poll(async () => card.evaluate((node) => {
    const pictures = [...node.querySelectorAll("img")];
    return pictures.every((item) => item.complete && item.naturalWidth > 0);
  })).toBe(true);
  await assertNoOverflow(page);
  const href = await card.getAttribute("href");
  expect(href).toBe(`/tournaments/${publicTournamentSlug}`);
  await withCandidatePublicPageNavigation(page, "tournament_detail_navigation", () => page.goto(href!), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_detail_navigation"));
  const overview = usesLegacyTournamentUI
    ? page.getByText("Описание", { exact: true })
    : page.getByRole("heading", { name: "О турнире" });
  await expect(overview).toBeVisible();
  const bracketLink = usesLegacyTournamentUI
    ? page.getByRole("link", { name: "Перейти к сетке" })
    : page.getByRole("tab", { name: "Сетка" });
  const bracketHref = await bracketLink.getAttribute("href");
  expect(bracketHref).toBe(`/tournaments/${publicTournamentSlug}/bracket`);
  // Load the public route in a second page without cancelling detail-page image requests.
  const bracketPage = await anonymous.newPage();
  await bracketPage.setViewportSize({ width: 1920, height: 1080 });
  await withCandidatePublicPageNavigation(bracketPage, "bracket_navigation", () => bracketPage.goto(bracketHref!, {
    waitUntil: "domcontentloaded",
    timeout: 15_000,
  }));
  await expect(bracketPage.getByTestId("bracket-shell").or(bracketPage.getByTestId("bracket-empty"))).toBeVisible();
  await settleCandidatePendingRscFetchesBeforeNavigation(bracketPage, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(bracketPage, "page_close", () => bracketPage.close(), "bracket_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await page.bringToFront();
  await withCandidatePublicPageNavigation(
    page,
    "home_reset_navigation",
    () => page.goto("/"),
    () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "home_reset_navigation"),
  );
  const initialNonce = await page.locator("script[nonce]").first().evaluate((element) => (element as HTMLScriptElement).nonce);
  expect(initialNonce).toBeTruthy();
  // The server already rendered the link. Wait for RootLayout's client-only
  // insertion effect before draining viewport prefetches on this document.
  await expect(page.locator('next-route-announcer[name="next-route-announcer"] #__next-route-announcer__[role="alert"]')).toHaveCount(1);
  await expect.poll(() => page.evaluate(() => document.visibilityState)).toBe("visible");
  const tournamentNavigationLink = page.locator('header.site-header nav a[href="/tournaments"]');
  await expect(tournamentNavigationLink).toHaveCount(1);
  await expect(tournamentNavigationLink).toBeVisible();
  assertCandidateTournamentListRscHealthy(evidence);
  await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePublicPageNavigation(page, "tournament_link_click", async () => {
    const linkDeparture = evidence.activeDeparturesByPage.get(page)!;
    linkDeparture.tournamentLinkPhase = "focus";
    await tournamentNavigationLink.focus();
    await expect(tournamentNavigationLink).toBeFocused();
    // Focus enables viewport prefetch. Observe intersection before draining
    // requests, including when the router already has the route cached.
    await expect(tournamentNavigationLink).toBeInViewport();
    // The earlier context drain precedes image settlement and focus. Keep any
    // later RSC requests inside this action until they reach a terminal event.
    await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation");
    assertCandidateTournamentListRscHealthy(evidence);
    linkDeparture.tournamentLinkPhase = "activation";
    await expect(tournamentNavigationLink).toBeFocused();
    await page.keyboard.press("Enter");
    assertCandidateTournamentListRscHealthy(evidence);
    linkDeparture.tournamentLinkPhase = "destination";
    await expect(page).toHaveURL(/\/tournaments$/u);
    await expect(tournamentNavigationLink).toContainClass("nav-link-active");
    await expect(card).toBeVisible();
    await expect.poll(async () => card.evaluate((node) => {
      const pictures = [...node.querySelectorAll("img")];
      return pictures.every((item) => item.complete && item.naturalWidth > 0);
    })).toBe(true);
    await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");
    assertCandidateTournamentListRscHealthy(evidence);
  });
  assertCandidateTournamentListRscHealthy(evidence);
  expect(await page.locator("script[nonce]").first().evaluate((element) => (element as HTMLScriptElement).nonce)).toBe(initialNonce);
  const hardReload = await withCandidatePublicPageNavigation(page, "tournament_hard_reload", () => page.reload(), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_hard_reload"));
  const reloadedPolicy = hardReload?.headers()["content-security-policy"] ?? "";
  const nonceMatch = reloadedPolicy.match(/'nonce-([^']+)'/u);
  expect(nonceMatch?.[1]).toBeTruthy();
  expect(nonceMatch?.[1]).not.toBe(initialNonce);
  await assertPolicy(anonymous);
  let adminApiStatus: number | "unavailable" | "invalid" = "unavailable";
  let adminPage: Page | null = null;
  let adminBrowserResponse: Response | null = null;
  let adminDiagnosticEmitted = false;
  const emitAdminDiagnostic = async (): Promise<void> => {
    if (adminDiagnosticEmitted) return;
    adminDiagnosticEmitted = true;
    try {
      emitCandidateAdminDenialDiagnostic(
        testInfo,
        evidence,
        adminApiStatus,
        adminBrowserResponse,
        adminPage,
        await currentCandidateContextCspCount(anonymous),
      );
    } catch { /* preserve the original access-denial assertion */ }
  };
  try {
    const admin = await anonymous.request.get(`${origin}/admin`, { maxRedirects: 0 });
    adminApiStatus = safeHttpStatus(admin.status());
    expect(admin.status()).toBe(404);
  } catch (error) {
    await emitAdminDiagnostic();
    throw error;
  }
  try {
    const createdAdminPage = await anonymous.newPage();
    adminPage = createdAdminPage;
    adminBrowserResponse = await withCandidatePublicPageNavigation(
      createdAdminPage,
      "admin_navigation",
      () => createdAdminPage.goto("/admin"),
    );
    await expect(createdAdminPage.getByRole("heading", { name: "404", exact: true })).toBeVisible();
    await expect(createdAdminPage.getByTestId("admin-console")).toHaveCount(0);
  } catch (error) {
    await emitAdminDiagnostic();
    throw error;
  }
  const contactBodies = new Map<string, string>();
  for (const route of ["/.well-known/security.txt", "/privacy", "/terms"]) {
    const response = await anonymous.request.get(`${origin}${route}`);
    expect(response.status()).toBe(200);
    const body = await response.text();
    contactBodies.set(route, body);
    expect(body).not.toContain("support@old-sparky.com");
    expect(body).not.toContain("mailto:");
  }
  expect(contactBodies.get("/.well-known/security.txt")).toContain("Contact: https://old-sparky.com/info#support");
  const cspViolationCount = await currentCandidateContextCspCount(anonymous);
  expect(adminPage).not.toBeNull();
  const ownedAdminDenial = allowOwnedAdminNotFoundConsoleError(
    evidence,
    adminPage!,
    adminApiStatus,
    adminBrowserResponse,
    cspViolationCount,
  );
  if (!ownedAdminDenial) await emitAdminDiagnostic();
  expect(ownedAdminDenial).toBe(true);
  await assertPolicy(anonymous);
  await settleCandidatePendingRscFetchesBeforeNavigation(adminPage!, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(adminPage!, "page_close", () => adminPage!.close(), "admin_navigation");
  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(page, "page_close", () => page.close(), "tournament_hard_reload");
  assertCandidateTournamentListRscHealthy(evidence);
  await settleCandidatePendingRscFetchesBeforeNavigation(mobilePage, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(mobilePage, "page_close", () => mobilePage.close(), "home_mobile_navigation");
  await assertPolicy(organizer);
  await organizer.close();
  await anonymous.close();
  assertCandidateTournamentListRscHealthy(evidence);
  await assertPolicy(anonymous);
});

test("candidate:public-content-rendering", async ({ page }, testInfo) => {
  const evidence = await attachPolicy(page.context(), testInfo);
  const external = new Set<string>();
  const sourceFulfilled = new Set<string>();
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];
  const publicFixtures = readPublicFixtures();
  const allowlistedImageHosts = new Set([
    "assets-bucket.deadlock-api.com",
    "cdn.old-sparky.com",
    "clan.fastly.steamstatic.com",
    "deadlock.io",
    "i2.ytimg.com",
    "i3.ytimg.com",
    "steamstore-a.akamaihd.net",
  ]);
  const allowlistedPatchSourceSuffixes = ["steampowered.com", "steamcommunity.com", "steamstatic.com", "akamaihd.net"];
  const sourceRoot = await page.request.get(`${origin}/`);
  const csp = sourceRoot.headers()["content-security-policy"] ?? "";
  const parseCspDirectives = (value: string): Map<string, string> => new Map(value.split(";").map((entry) => {
    const [name, ...sources] = entry.trim().split(/\s+/u);
    return [name, sources.join(" ")];
  }));
  const cspDirectives = parseCspDirectives(csp);
  const cspEntries = csp.split(";");
  expect(cspDirectives.size).toBe(cspEntries.length);
  const scriptSources = cspDirectives.get("script-src")?.split(/\s+/u) ?? [];
  const nonceSource = scriptSources.find((source) => /^'nonce-[A-Za-z0-9+/_=-]+'$/u.test(source));
  expect(nonceSource).toMatch(/^'nonce-[A-Za-z0-9+/_=-]+'$/u);
  const expectedScriptSources = (nonce: string) => usesLegacyBaselineCsp
    ? `${nonce} 'unsafe-inline' 'unsafe-eval' 'strict-dynamic' https: http:`
    : `${nonce} 'strict-dynamic'`;
  const imageSources = "'self' blob: https://cdn.old-sparky.com https://steamstore-a.akamaihd.net https://clan.fastly.steamstatic.com https://deadlock.io https://assets-bucket.deadlock-api.com https://i2.ytimg.com https://i3.ytimg.com";
  const expectedCspDirectives = new Map<string, string>([
    ["default-src", "'none'"],
    ["base-uri", "'none'"],
    ["form-action", "'self'"],
    ["frame-ancestors", "'none'"],
    ["object-src", "'none'"],
    ["script-src", expectedScriptSources(nonceSource ?? "")],
    ["script-src-attr", "'none'"],
    ["style-src", `'self' ${nonceSource ?? ""}`],
    ["style-src-attr", usesLegacyBaselineCsp ? "'unsafe-inline'" : "'none'"],
    ["img-src", usesLegacyBaselineCsp
      ? `${imageSources} https://pagead2.googlesyndication.com https://googleads.g.doubleclick.net https://csi.gstatic.com`
      : imageSources],
    ["connect-src", usesLegacyBaselineCsp
      ? "'self' https://pagead2.googlesyndication.com https://googleads.g.doubleclick.net https://fundingchoicesmessages.google.com https://csi.gstatic.com"
      : "'self'"],
    ["frame-src", usesLegacyBaselineCsp
      ? "https://challenges.cloudflare.com https://googleads.g.doubleclick.net https://tpc.googlesyndication.com"
      : "https://challenges.cloudflare.com"],
    ["font-src", "'self'"],
    ["manifest-src", "'self'"],
    ["media-src", "'none'"],
    ["worker-src", "'self'"],
    ["report-uri", "/api/v1/security/csp-report"],
    ["report-to", "csp-endpoint"],
  ]);
  const candidateDocumentCspPolicy = (
    headerValue: string | undefined,
    reportOnlyValue: string | undefined,
  ): CandidateDocumentCspPolicy => {
    if (!headerValue) return "missing";
    if (reportOnlyValue !== undefined) return "mismatch";
    const directives = parseCspDirectives(headerValue);
    const entries = headerValue.split(";");
    if (directives.size !== entries.length
      || [...directives.keys()].sort().join("\0") !== [...expectedCspDirectives.keys()].sort().join("\0")) {
      return "mismatch";
    }
    const actualScriptSources = directives.get("script-src")?.split(/\s+/u) ?? [];
    const actualNonceSource = actualScriptSources.find((source) => /^'nonce-[A-Za-z0-9+/_=-]+'$/u.test(source));
    if (!actualNonceSource) return "mismatch";
    for (const [directive, sources] of expectedCspDirectives) {
      const actualSources = directives.get(directive);
      if (directive === "script-src") {
        if (actualSources !== expectedScriptSources(actualNonceSource)) return "mismatch";
      } else if (directive === "style-src") {
        const expectedDocumentStyleSources = `'self' ${actualNonceSource}`;
        if (actualSources !== expectedDocumentStyleSources) return "mismatch";
      } else if (actualSources !== sources) {
        return "mismatch";
      }
    }
    return "expected";
  };
  expect([...cspDirectives.keys()].sort()).toEqual([...expectedCspDirectives.keys()].sort());
  for (const [directive, sources] of expectedCspDirectives) {
    expect(cspDirectives.get(directive), directive).toBe(sources);
  }
  expect(sourceRoot.headers()["content-security-policy-report-only"]).toBeUndefined();
  const imgDirective = csp.split(";").map((value) => value.trim()).find((value) => value.startsWith("img-src ")) ?? "";
  const cspImageHosts = new Set(imgDirective.split(/\s+/u).slice(1).flatMap((value) => {
    if (!value.startsWith("https://")) return [];
    try { return [new URL(value).hostname]; } catch { return []; }
  }));
  expect(imgDirective).not.toBe("");
  const sourceImageUrls = publicFixtures.details.flatMap((detail) => detail.sections.flatMap((section) => [
    section.hero_image_url,
    ...(section.hero_image_candidates ?? []),
    section.item_icon_url,
    section.objective_icon_url,
    ...section.abilities.map((ability) => ability.icon_url),
    ...(section.change_references ?? []).flatMap((reference) => reference.entities.map((entity) => entity.icon_url)),
    ...section.changes.filter((change) => /^https:\/\/clan\.fastly\.steamstatic\.com\/images\//u.test(change)),
    ...section.abilities.flatMap((ability) => ability.changes.filter((change) => /^https:\/\/clan\.fastly\.steamstatic\.com\/images\//u.test(change))),
  ].filter((value): value is string => Boolean(value))));
  for (const detail of publicFixtures.details) {
    const sourceUrl = new URL(detail.url);
    expect(sourceUrl.protocol).toBe("https:");
    expect(allowlistedPatchSourceSuffixes.some((suffix) => sourceUrl.hostname === suffix || sourceUrl.hostname.endsWith(`.${suffix}`))).toBe(true);
  }
  for (const value of sourceImageUrls) {
    const url = new URL(value, origin);
    expect(url.protocol).toBe("https:");
    if (url.origin !== origin) {
      expect(allowlistedImageHosts.has(url.hostname)).toBe(true);
      expect(cspImageHosts.has(url.hostname)).toBe(true);
    }
  }
  const indexResponse = await page.request.get(`${origin}/api/v1/content/patch-index`);
  expect(indexResponse.status()).toBe(200);
  const servedIndex = await indexResponse.json() as { patches?: Array<{ id?: unknown; published_at?: unknown }> };
  const expectedIndexHead = publicFixtures.index.patches.slice(0, 4);
  expect(servedIndex.patches?.slice(0, 4).map((entry) => entry.id)).toEqual(expectedIndexHead.map((entry) => entry.id));
  expect(servedIndex.patches?.slice(0, 4).map((entry) => Date.parse(String(entry.published_at))))
    .toEqual(expectedIndexHead.map((entry) => Date.parse(String(entry.published_at))));
  for (const expected of publicFixtures.details) {
    const apiResponse = await page.request.get(`${origin}/api/v1/content/patches/${expected.id}`);
    expect(apiResponse.status()).toBe(200);
    const actual = await apiResponse.json() as PlatformPatchDetail & { title?: string; published_at?: string; url?: string; content?: string };
    expect(actual.id).toBe(expected.id);
    expect(actual.title).toBe(expected.title);
    expect(actual.published_at).toBe(expected.published_at);
    expect(actual.url).toBe(expected.url);
    expect(actual.content).toBe(expected.content);
    expect(actual.sections).toEqual(expected.sections);
    expect(actual.canonical_entity_names).toEqual(expected.canonical_entity_names);
    expect(actual.hero_metadata_pending).toBe(expected.hero_metadata_pending);
    expect(patchAcceptanceIssues(actual)).toEqual([]);
  }
  const renderableSourceImages = new Map<string, Buffer>();
  const fallbackProbeBytes = publicFixtures.images.get(publicFixtures.manifest.image_probes[0]!.url)!;
  for (const value of sourceImageUrls) {
    const url = new URL(value, origin);
    if (url.origin !== origin) renderableSourceImages.set(url.toString(), publicFixtures.images.get(url.toString()) ?? fallbackProbeBytes);
  }
  const imageProbeUrls = publicFixtures.manifest.image_probes.map((probe) => probe.url);
  const imageProbeIndexByUrl = new Map(imageProbeUrls.map((url, index) => [url, index] as const));
  const imgSrcSources = imgDirective.split(/\s+/u).slice(1);
  const imageProbeStates: CandidateImageProbeDiagnostic[] = imageProbeUrls.map((url, index) => {
    const probeUrl = new URL(url, origin);
    const cspAllowed = probeUrl.origin === new URL(origin).origin
      ? imgSrcSources.includes("'self'")
      : probeUrl.protocol === "https:" && cspImageHosts.has(probeUrl.hostname);
    return {
      index,
      request_count: 0,
      route_hit_count: 0,
      fulfilled: false,
      status: "unavailable",
      mime: "unavailable",
      failure: "not_requested",
      csp_allowed: cspAllowed,
      source_match: "unavailable",
    };
  });
  for (const [url, bytes] of publicFixtures.images) renderableSourceImages.set(url, bytes);
  page.on("request", (request: Request) => {
    const probeIndex = imageProbeIndexByUrl.get(request.url());
    if (probeIndex !== undefined) {
      const state = imageProbeStates[probeIndex]!;
      state.request_count = Math.min(255, state.request_count + 1);
      if (state.failure === "not_requested") state.failure = "none";
    }
    try {
      const url = new URL(request.url());
      if (url.origin === origin) return;
      if (renderableSourceImages.has(url.toString())) sourceFulfilled.add(url.toString());
      else external.add(url.origin);
    } catch { external.add("invalid"); }
  });
  page.on("response", (response) => {
    const probeIndex = imageProbeIndexByUrl.get(response.url());
    if (probeIndex === undefined) return;
    const state = imageProbeStates[probeIndex]!;
    state.status = safeHttpStatus(response.status());
    state.mime = candidateImageMimeCategory(response.headers()["content-type"]);
  });
  page.on("requestfailed", (request) => {
    const probeIndex = imageProbeIndexByUrl.get(request.url());
    if (probeIndex !== undefined) imageProbeStates[probeIndex]!.failure = candidateImageFailureCode(request.failure()?.errorText);
  });
  page.on("pageerror", () => pageErrors.push("page-error"));
  page.on("console", (message) => { if (message.type() === "error") consoleErrors.push("console-error"); });
  const { index, details, images } = publicFixtures;
  for (const detail of details) expect(patchAcceptanceIssues(detail)).toEqual([]);
  await page.route(`${origin}/api/v1/content/patch-index`, async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(index) });
  });
  for (const detail of details) {
    await page.route(`${origin}/api/v1/content/patches/${detail.id}`, async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(detail) });
    });
  }
  for (const [url, bytes] of images) {
    const probeIndex = imageProbeIndexByUrl.get(url);
    await page.route(url, async (route) => {
      if (probeIndex !== undefined) {
        const state = imageProbeStates[probeIndex]!;
        state.route_hit_count = Math.min(255, state.route_hit_count + 1);
      }
      await route.fulfill({ status: 200, contentType: "image/png", body: bytes });
      if (probeIndex !== undefined) imageProbeStates[probeIndex]!.fulfilled = true;
    });
  }
  for (const [url, bytes] of renderableSourceImages) {
    if (images.has(url)) continue;
    await page.route(url, async (route) => {
      await route.fulfill({ status: 200, contentType: "image/png", body: bytes });
    });
  }
  for (const detail of details) await expectRenderedPublicPatch(page, detail);
  const currentPatch = details[0]!;
  const localPatch = {
    ...currentPatch,
    sections: [...currentPatch.sections, {
      kind: "objective",
      title: "Urn",
      hero_name: null,
      objective_key: "urn",
      objective_icon_url: publicFixtures.manifest.image_probes[0].url,
      changes: ["Candidate release fixture render"],
      abilities: [],
    }, {
      kind: "objective",
      title: "Unstable Rift",
      hero_name: null,
      objective_key: "unstable_rift",
      objective_icon_url: publicFixtures.manifest.image_probes[1].url,
      changes: ["Candidate release fixture render"],
      abilities: [],
    }],
  };
  await page.route(`${origin}/api/v1/content/patches/${currentPatch.id}`, async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(localPatch) });
  });
  for (const state of imageProbeStates) {
    state.request_count = 0;
    state.route_hit_count = 0;
    state.fulfilled = false;
    state.status = "unavailable";
    state.mime = "unavailable";
    state.failure = "not_requested";
    state.source_match = "unavailable";
  }
  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");
  const patchDocumentResponse = await withCandidatePageDeparture(
    page,
    "navigation",
    () => page.goto(`/patches/${currentPatch.id}`),
  );
  const patchDocumentHeaders = patchDocumentResponse?.headers();
  const documentCspHeader = patchDocumentHeaders?.["content-security-policy"];
  const documentCspPresent = Boolean(documentCspHeader);
  const documentCspPolicy = patchDocumentResponse
    ? candidateDocumentCspPolicy(documentCspHeader, patchDocumentHeaders?.["content-security-policy-report-only"])
    : "unavailable";
  if (documentCspPolicy !== "expected") {
    let beforeCount = 0;
    try {
      beforeCount = await page.evaluate(() => (
        (window as unknown as { __candidateCspViolations?: CspEvidence[] }).__candidateCspViolations?.length ?? 0
      ));
    } catch { /* diagnostic has closed-page fallbacks */ }
    try {
      await emitCandidateCspProbeDiagnostic(
        page,
        testInfo,
        evidence,
        beforeCount,
        "document_header",
        documentCspPresent,
        documentCspPolicy,
      );
    } catch { /* preserve the strict document CSP assertion */ }
  }
  expect(documentCspPolicy).toBe("expected");
  await expect(page.locator(".patch-article")).toBeVisible();
  await expect(page.locator(".patch-section")).toHaveCount(currentPatch.sections.length + 2);
  const allObjectiveImages = page.locator(".patch-objective-image");
  const allObjectiveFallbacks = page.locator(".patch-objective-fallback");
  const probeSections = [0, 1].map((probeIndex) =>
    page.locator(".patch-section").nth(currentPatch.sections.length + probeIndex),
  );
  const probeImages = probeSections.map((section) => section.locator(".patch-objective-image"));
  const emitImageDiagnostic = async (): Promise<void> => {
    let dom: {
      availability: "available" | "page_closed" | "unavailable";
      image_count: number | "unavailable";
      fallback_count: number | "unavailable";
      loaded_count: number | "unavailable";
      dimensions_count: number | "unavailable";
      global_image_count: number | "unavailable";
      global_fallback_count: number | "unavailable";
    } = {
      availability: page.isClosed() ? "page_closed" : "unavailable",
      image_count: "unavailable",
      fallback_count: "unavailable",
      loaded_count: "unavailable",
      dimensions_count: "unavailable",
      global_image_count: "unavailable",
      global_fallback_count: "unavailable",
    };
    const probes: CandidateImageProbeDiagnostic[] = imageProbeStates.map((state) => ({
      ...state,
      source_match: "unavailable",
    }));
    let imgSrcViolationCount: number | "unavailable" = "unavailable";
    if (!page.isClosed()) {
      try {
        const probeDom = await Promise.all(probeImages.map(async (image, probeIndex) => {
          const imageState = await image.evaluateAll((elements) => elements.map((element) => {
            const current = element as HTMLImageElement;
            return {
              complete: current.complete,
              hasDimensions: current.naturalWidth > 0 && current.naturalHeight > 0,
              currentSrc: current.currentSrc,
            };
          }));
          const fallbackCount = await probeSections[probeIndex]!.locator(".patch-objective-fallback").count();
          const state = imageProbeStates[probeIndex]!;
          if (state.failure === "none" && fallbackCount > 0) {
            const successfulPngResponse = typeof state.status === "number"
              && state.status >= 200 && state.status < 300 && state.mime === "image_png" && state.fulfilled;
            state.failure = !state.csp_allowed
              ? "blocked_csp"
              : successfulPngResponse ? "decode" : "unknown";
          }
          probes[probeIndex] = {
            ...state,
            source_match: imageState.length === 1 && imageState[0]!.currentSrc === imageProbeUrls[probeIndex],
          };
          return {
            imageCount: imageState.length,
            fallbackCount,
            loadedCount: imageState.filter((item) => item.complete).length,
            dimensionsCount: imageState.filter((item) => item.hasDimensions).length,
          };
        }));
        const [globalImageCount, globalFallbackCount] = await Promise.all([
          allObjectiveImages.count(),
          allObjectiveFallbacks.count(),
        ]);
        imgSrcViolationCount = Math.min(255, await page.evaluate(() => {
          const violations = (window as unknown as { __candidateCspViolations?: CspEvidence[] }).__candidateCspViolations;
          return Array.isArray(violations)
            ? violations.filter((item) => item.effectiveDirective === "img-src" && item.disposition === "enforce").length
            : 0;
        }));
        dom = {
          availability: "available",
          image_count: Math.min(255, probeDom.reduce((count, item) => count + item.imageCount, 0)),
          fallback_count: Math.min(255, probeDom.reduce((count, item) => count + item.fallbackCount, 0)),
          loaded_count: Math.min(255, probeDom.reduce((count, item) => count + item.loadedCount, 0)),
          dimensions_count: Math.min(255, probeDom.reduce((count, item) => count + item.dimensionsCount, 0)),
          global_image_count: Math.min(255, globalImageCount),
          global_fallback_count: Math.min(255, globalFallbackCount),
        };
      } catch {
        dom = {
          availability: page.isClosed() ? "page_closed" : "unavailable",
          image_count: "unavailable",
          fallback_count: "unavailable",
          loaded_count: "unavailable",
          dimensions_count: "unavailable",
          global_image_count: "unavailable",
          global_fallback_count: "unavailable",
        };
        imgSrcViolationCount = "unavailable";
      }
    }
    console.info("[candidate-image-diagnostic]", JSON.stringify({
      project: testInfo.project.name,
      checkpoint: "objective_icons",
      probes,
      dom,
      csp: {
        img_src_matches_expected: cspDirectives.get("img-src") === expectedCspDirectives.get("img-src"),
        img_src_violation_count: imgSrcViolationCount,
      },
    }));
  };
  try {
    for (const image of probeImages) await expect(image).toHaveCount(1);
    for (const image of probeImages) await expectDecodedCandidateImage(image);
    const currentSources = await Promise.all(probeImages.map((image) =>
      image.evaluate((element) => (element as HTMLImageElement).currentSrc),
    ));
    expect(currentSources).toEqual(imageProbeUrls);
  } catch (error) {
    try { await emitImageDiagnostic(); } catch { /* preserve the original image assertion failure */ }
    throw error;
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await assertNoOverflow(page);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await assertNoOverflow(page);
  await assertPolicy(page.context());
  expect(external.size).toBe(0);
  expect(pageErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
  const cspProbeNonce = /(?:^|;)\s*script-src\s+[^;]*'nonce-([^']+)'/u.exec(documentCspHeader ?? "")?.[1];
  expect(cspProbeNonce).toMatch(/^[A-Za-z0-9+/_=-]{16,128}$/u);
  if (!documentCspHeader || !cspProbeNonce) throw new Error("Validated document CSP nonce is unavailable.");
  const cspProbePage = await page.context().newPage();
  const cspProbeDocumentUrl = new URL(candidateCspProbeDocumentPath, origin).toString();
  await cspProbePage.route(cspProbeDocumentUrl, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "text/html; charset=utf-8",
      headers: { "Content-Security-Policy": documentCspHeader },
      body: buildCandidateCspProbeDocument(cspProbeNonce),
    });
  }, { times: 1 });
  const directivesBefore = 0;
  try {
    const probeResponse = await withCandidatePageDeparture(
      cspProbePage,
      "navigation",
      () => cspProbePage.goto(cspProbeDocumentUrl),
    );
    expect(probeResponse?.status()).toBe(200);
    expect(probeResponse?.headers()["content-security-policy"]).toBe(documentCspHeader);
    expect(probeResponse?.headers()["content-security-policy-report-only"]).toBeUndefined();
    await expect.poll(() => cspProbePage.evaluate(() => (
      (window as unknown as { __candidateCspViolations: CspEvidence[] }).__candidateCspViolations.length
    ))).toBeGreaterThanOrEqual(directivesBefore + 3);
    const cspProbes = await cspProbePage.evaluate((startCount) => (
      (window as unknown as { __candidateCspViolations: CspEvidence[] }).__candidateCspViolations.slice(startCount)
    ), directivesBefore);
    expect(cspProbes.every((event) => event.disposition === "enforce")).toBe(true);
    expect(cspProbes.map((event) => event.effectiveDirective)).toContain("img-src");
    expect(cspProbes.map((event) => event.effectiveDirective)).toContain("connect-src");
    expect(cspProbes.some((event) => event.effectiveDirective === "script-src" || event.effectiveDirective === "script-src-elem")).toBe(true);
    expect(cspProbes.some((event) => event.blockedURI === "inline")).toBe(true);
    expect(cspProbes.some((event) => event.blockedURI.includes("candidate-csp-probe.invalid"))).toBe(true);
    expect(await cspProbePage.evaluate(() => (window as unknown as { __candidateInlineProbe?: boolean }).__candidateInlineProbe)).toBe(false);
    expect(await cspProbePage.evaluate(() => (window as unknown as { __candidateNonceControlExecuted?: boolean }).__candidateNonceControlExecuted)).toBe(true);
    expect(evidence.cspProbeRoutes.image.hit_count).toBe(0);
    expect(evidence.cspProbeRoutes.image.abort_count).toBe(0);
    expect(evidence.cspProbeRoutes.fetch.hit_count).toBe(0);
    expect(evidence.cspProbeRoutes.fetch.abort_count).toBe(0);
    expect([...evidence.externalOrigins].every((requestOrigin) => requestOrigin === candidateCspProbeOrigin)).toBe(true);
    expect([...external]).toEqual([]);
  } catch (error) {
    try {
      await emitCandidateCspProbeDiagnostic(
        cspProbePage,
        testInfo,
        evidence,
        directivesBefore,
        "negative_probes",
        documentCspPresent,
        documentCspPolicy,
      );
    } catch { /* preserve the original CSP assertion failure */ }
    throw error;
  }
  expect([...sourceFulfilled]).toEqual(expect.arrayContaining(publicFixtures.manifest.image_probes.map((entry) => entry.url)));
});

test("candidate:user-workflow", async ({ browser }, testInfo) => {
  const contexts: BrowserContext[] = [];
  const cleanupFailures: CandidateWorkflowCleanupFailure[] = [];
  const workflowApiTrace: CandidateWorkflowApiTrace = {
    operation: "none",
    stage: "none",
    expectedStatus: "unavailable",
    actualStatus: "unavailable",
  };
  let organizer!: BrowserContext;
  let player!: BrowserContext;
  const helpers: BrowserContext[] = [];
  let primaryFailurePresent = false;
  let workflowCheckpoint: CandidateWorkflowCheckpoint = "setup_sessions";
  try {
    const sessions = loadSessions();
    const projectSessions = sessions.sessions_by_project[testInfo.project.name]!;
    const tournamentIdentityForRun = tournamentIdentity(testInfo, "user");
    workflowCheckpoint = "setup_contexts";
    organizer = await contextWithSession(browser, projectSessions.organizer, sessions.cookie_name, testInfo);
    contexts.push(organizer);
    workflowCleanupRoleByContext.set(organizer, "organizer");
    workflowApiTraceByContext.set(organizer, workflowApiTrace);
    player = await contextWithSession(browser, projectSessions.player, sessions.cookie_name, testInfo);
    contexts.push(player);
    workflowCleanupRoleByContext.set(player, "player");
    workflowApiTraceByContext.set(player, workflowApiTrace);
    for (const token of projectSessions.roster) {
      const context = await contextWithSession(browser, token, sessions.cookie_name, testInfo);
      helpers.push(context);
      contexts.push(context);
      workflowCleanupRoleByContext.set(context, "roster");
      workflowApiTraceByContext.set(context, workflowApiTrace);
    }
    expect(contexts).toHaveLength(14);

    workflowCheckpoint = "player_clock_install";
    await player.clock.install();

    workflowCheckpoint = "cover_upload";
    const coverPage = await organizer.newPage();
    await withCandidatePageDeparture(coverPage, "navigation", () => coverPage.goto("/tournaments/new"), "cover_upload");
    const coverPreview = coverPage.locator(".cover-box .cover-preview-image");
    // A template change proves the form handles input before selecting a file.
    await coverPage.getByRole("button", { name: "Шаблон 2", exact: true }).click();
    await expect(coverPreview).toHaveAttribute("src", /tournament-cover-template-2-v1\.webp/u);
    await coverPage.getByLabel("Загрузить обложку турнира").setInputFiles({
      name: `${marker}-cover.png`,
      mimeType: "image/png",
      buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lq2ZAAAAAElFTkSuQmCC", "base64"),
    });
    await expect(coverPreview).toHaveAttribute("src", /^blob:/u);
    await expect(coverPreview).toHaveCSS("object-fit", "cover");
    await withCandidatePageDeparture(coverPage, "page_close", () => coverPage.close(), "cover_upload");

    workflowCheckpoint = "profile_edit";
    const playerPage = await player.newPage();
    await withCandidatePageDeparture(playerPage, "navigation", () => playerPage.goto("/profile/me"), "profile_edit");
    const legacyEditor = process.env.PLATFORM_CANDIDATE_ROLE === "baseline"
      && await playerPage.getByTestId("profile-save-settings-button").count() === 1;
    await playerPage.getByTestId("profile-pill-phantom").click();
    await playerPage.getByTestId("profile-pill-vi").click();
    if (!legacyEditor) await playerPage.getByTestId("profile-hours").click();
    await playerPage.getByTestId("profile-pill-1501-2000").click();
    const carryRole = playerPage.getByTestId("profile-pill-carry");
    await expect(carryRole).toHaveClass(/(?:^|\s)active(?:\s|$)/u);
    if (!legacyEditor) await playerPage.getByRole("tab", { name: "Мои герои" }).click();
    const activeHeroes = playerPage.locator("#panel-heroes:not([hidden])");
    const seededHeroes = candidateProfileHeroOrder.map((name) => (
      legacyEditor ? playerPage.locator(
        `.tournament-profile-heroes .heroes-grid > button.hero-card:has(> span:text-is("${name}"))`,
      ) : activeHeroes.locator(".profile-portraits").getByTestId("profile-hero-" + name.toLowerCase().replaceAll(" ", "-"))
    ));
    const heroSelection = legacyEditor ? playerPage.locator(".tournament-profile-heroes .selected-badge")
      : activeHeroes.getByTestId("profile-selected");
    try {
      await expect(heroSelection).toHaveText("Выбрано: 3/3");
      for (const hero of seededHeroes) {
        await expect(hero).toHaveClass(/(?:^|\s)selected(?:\s|$)/u);
      }
      await seededHeroes[0]!.click();
      await expect(heroSelection).toHaveText("Выбрано: 2/3");
      await expect(seededHeroes[0]!).not.toHaveClass(/(?:^|\s)selected(?:\s|$)/u);
      await seededHeroes[0]!.click();
      await expect(heroSelection).toHaveText("Выбрано: 3/3");
      for (const hero of seededHeroes) {
        await expect(hero).toHaveClass(/(?:^|\s)selected(?:\s|$)/u);
      }
    } catch (error) {
      await emitCandidateProfileSelectionDiagnostic(player, playerPage, testInfo, seededHeroes);
      throw error;
    }
    if (!legacyEditor) await playerPage.getByRole("tab", { name: "Игровые данные" }).click();
    workflowCheckpoint = "profile_save";
    const profileSave = playerPage.waitForResponse((response) => response.request().method() === "PUT" && new URL(response.url()).pathname === "/api/v1/profiles/me/deadlock");
    await playerPage.getByTestId("profile-pill-support").click();
    if (legacyEditor) await playerPage.getByTestId("profile-save-settings-button").click();
    expect((await profileSave).status()).toBe(200);
    await expect(playerPage.getByTestId(legacyEditor ? "profile-save-settings-button" : "profile-save-status")).toHaveText(/Сохранено/u);

    workflowCheckpoint = "tournament_create";
    const tournament = await apiJson<{ slug: string }>(organizer, "POST", "/tournaments", {
      name: tournamentIdentityForRun.name,
      description: tournamentIdentityForRun.description,
      visibility: "invite_only",
      format_slug: "solo",
      allowed_ranks: ["Eternus", "Ascendant", "Phantom", "Oracle", "Emissary", "Ritualist"],
      max_participants: 14,
      match_format: "bo1",
      final_format: "bo1",
      teams_count: 2,
    }, 201, "tournament_create");
    const slug = tournament.slug;
    workflowCheckpoint = "registration";
    await apiJson(organizer, "PATCH", `/tournaments/${slug}/status`, { status: "registration_open" }, 200, "registration_open");
    const invite = await apiJson<{ code: string }>(organizer, "POST", `/tournaments/${slug}/invites`, { note: marker, max_uses: 20, expires_at: null }, 201, "invite_create");
    await apiJson(organizer, "POST", `/tournaments/${slug}/join`, { entry_type: "solo" }, 201, "organizer_join");
    for (const context of helpers) {
      await apiJson(context, "POST", "/tournaments/invites/claim", { code: invite.code, entry_type: "solo", team_name: null }, 201, "invite_claim");
      await apiJson(context, "POST", `/tournaments/${slug}/join`, { entry_type: "solo", invite_code: invite.code }, 201, "helper_join");
    }
    workflowCheckpoint = "registration_ui";
    await withCandidatePageDeparture(playerPage, "navigation", () => playerPage.goto("/tournaments"), "registration_ui");
    // The server renders the invite input editable. Its sibling search filter
    // is enabled only after mount. Drain focus-related work before router.push.
    await expect(playerPage.locator('next-route-announcer[name="next-route-announcer"] #__next-route-announcer__[role="alert"]')).toHaveCount(1);
    await expect.poll(() => playerPage.evaluate(() => document.visibilityState)).toBe("visible");
    await expect(playerPage.getByTestId("tournament-search-filter")).toBeEnabled();
    const inviteInput = playerPage.getByLabel("Код приглашения");
    await expect(inviteInput).toBeVisible();
    await expect(inviteInput).toBeEditable();
    await inviteInput.focus();
    await expect(inviteInput).toBeFocused();
    await settleCandidatePendingRscFetchesBeforeNavigation(playerPage, true, "tournament_list_navigation");
    const normalizedInviteCode = invite.code.trim().toUpperCase();
    const inviteTargetPath = `/tournaments/${encodeURIComponent(slug)}`;
    const inviteFlightWaiter = candidateInviteFlight.waitForCandidateInviteFlight(playerPage, {
      origin,
      pathname: inviteTargetPath,
      inviteCode: normalizedInviteCode,
    });
    try {
      await withCandidatePageDeparture(playerPage, "navigation", async () => {
        await inviteInput.fill(invite.code);
        await expect(playerPage).toHaveURL(`${origin}${inviteTargetPath}?invite_code=${encodeURIComponent(normalizedInviteCode)}`);
      }, "registration_ui");
      expect(
        await inviteFlightWaiter.promise,
        "Candidate invite route response must return HTTP 200 and finish.",
      ).toBe("completed");
      await expect(playerPage.getByRole("button", { name: "Зарегистрироваться" })).toBeVisible();
    } finally {
      // Preserve a settled failure even if the exact URL assertion failed first.
      const outcome = inviteFlightWaiter.cancel();
      if (outcome !== "completed") workflowApiTrace.inviteFlightFailure = outcome;
    }
    await playerPage.getByRole("button", { name: "Зарегистрироваться" }).click();
    if (!usesLegacyTournamentUI) {
      await playerPage.getByRole("button", { name: "Подтвердить регистрацию" }).click();
      await playerPage.getByTestId("stage-0").click();
    }
    await expect(playerPage.getByRole("button", { name: "Отменить регистрацию" })).toBeVisible();
    const registrationResult = usesLegacyTournamentUI
      ? playerPage.getByText("Регистрация завершена", { exact: true })
      : playerPage.getByRole("heading", { name: "Вы зарегистрированы" });
    await expect(registrationResult).toBeVisible();

    workflowCheckpoint = "ready_check";
    await apiJson(organizer, "PATCH", `/tournaments/${slug}/status`, { status: "registration_closed" }, 200, "registration_close");
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/ready-check/start`, undefined, 201, "ready_check_start");
    await withCandidatePageDeparture(playerPage, "navigation", () => playerPage.reload(), "ready_check");
    await playerPage.getByRole("button", { name: "Подтвердить участие" }).click();
    await expect(playerPage.getByRole("button", { name: "Отменить подтверждение" })).toBeVisible();
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/ready-check/vote`, { choice: "yes" }, 200, "ready_check_vote");
    for (const context of helpers) await apiJson(context, "POST", `/tournaments/${slug}/deadlock/ready-check/vote`, { choice: "yes" }, 200, "ready_check_vote");
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/ready-check/close`, undefined, 200, "ready_check_close");
    workflowCheckpoint = "assignment";
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/captain-round/start`, { teams_count: 2 }, 201, "captain_round_start");
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/auto-assignment/run-async`, undefined, 202, "auto_assignment_enqueue");
    const deadline = Date.now() + 60_000;
    let run: { id: string; status: string; teams: unknown[] } | null = null;
    while (Date.now() < deadline) {
      const state: { latest_run: { id: string; status: string; teams: unknown[] } | null } = await apiJson(organizer, "GET", `/tournaments/${slug}/deadlock/auto-assignment`, undefined, 200, "auto_assignment_poll");
      run = state.latest_run;
      if (run && ["generated", "draft"].includes(run.status) && run.teams.length === 2) break;
      if (run && ["failed", "cancelled"].includes(run.status)) throw new Error("Candidate assignment did not complete.");
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    expect(run && run.teams.length === 2).toBeTruthy();
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/auto-assignment/${run!.id}/publish`, undefined, 200, "auto_assignment_publish");
    await apiJson(organizer, "POST", `/tournaments/${slug}/deadlock/auto-assignment/${run!.id}/lock`, undefined, 200, "auto_assignment_lock");
    workflowCheckpoint = "bracket_player_page_create";
    const playerBracket = await player.newPage();
    workflowCheckpoint = "bracket_player_navigation";
    await withCandidatePageDeparture(playerBracket, "navigation", () => playerBracket.goto(`/tournaments/${slug}/bracket`), "bracket_player_navigation");
    workflowCheckpoint = "bracket_player_shell";
    await expect(playerBracket.getByTestId("bracket-shell")).toBeVisible();
    workflowCheckpoint = "bracket_organizer_page_create";
    const organizerPage = await organizer.newPage();
    workflowCheckpoint = "bracket_organizer_navigation";
    await withCandidatePageDeparture(organizerPage, "navigation", () => organizerPage.goto(`/tournaments/${slug}/bracket`), "bracket_organizer_navigation");
    workflowCheckpoint = "bracket_organizer_shell";
    await expect(organizerPage.getByTestId("bracket-shell")).toBeVisible();
    workflowCheckpoint = "bracket_summary";
    const bracket = await apiJson<{ revision: number; matches: Array<{ id: string; round_number: number }> }>(organizer, "GET", `/tournaments/${slug}/bracket?teams_view=summary`, undefined, 200, "bracket_summary");
    workflowCheckpoint = "bracket_match_lookup";
    const match = bracket.matches.find((item) => item.round_number === 1);
    expect(match).toBeTruthy();
    const scheduled = new Date(Date.now() + 60 * 60 * 1000).toISOString();
    let backgroundBracketRequests = 0;
    const recordBackgroundBracketRequest = (request: Request) => {
      const requestUrl = new URL(request.url());
      if (request.method() === "GET" && requestUrl.pathname.startsWith(`/api/v1/tournaments/${slug}/bracket`)) {
        backgroundBracketRequests += 1;
      }
    };
    playerBracket.on("request", recordBackgroundBracketRequest);
    workflowCheckpoint = "match_schedule";
    await apiJson(organizer, "PATCH", `/tournaments/${slug}/matches/${match!.id}/schedule`, { scheduled_at: scheduled, expected_revision: bracket.revision }, 200, "match_schedule");
    workflowCheckpoint = "match_schedule_clock";
    await playerBracket.clock.runFor(2_000);
    workflowCheckpoint = "match_schedule_no_refetch_check";
    expect(backgroundBracketRequests).toBe(0);
    playerBracket.off("request", recordBackgroundBracketRequest);
    workflowCheckpoint = "bracket_player_reload";
    await withCandidatePageDeparture(playerBracket, "navigation", () => playerBracket.reload(), "bracket_player_reload");
    const expectedTime = Date.parse(scheduled);
    workflowCheckpoint = "bracket_schedule_display";
    await expect.poll(async () => playerBracket.locator("time[datetime]").evaluateAll((items, targetTime) => items.some((item) => {
      const value = item.getAttribute("datetime");
      const parsed = value ? Date.parse(value) : Number.NaN;
      return Number.isFinite(parsed) && Math.abs(parsed - targetTime) <= 5_000;
    }), expectedTime)).toBe(true);
    workflowCheckpoint = "bracket_organizer_reload";
    await withCandidatePageDeparture(organizerPage, "navigation", () => organizerPage.reload(), "bracket_organizer_reload");
    const organizerMatchCards = organizerPage.getByTestId("bracket-match");
    await expect(organizerMatchCards).toHaveCount(1);
    const organizerMatchCard = organizerMatchCards.first();
    if (!usesLegacyTournamentUI) {
      await organizerPage.getByTestId("bracket-schedule-mode").click();
      await organizerMatchCard.getByRole("button", { name: "Назначить время · Матч #1" }).click();
    }
    await expect(organizerMatchCard.getByRole("button", { name: "ОК" })).toBeVisible();
    const moscowParts = new Intl.DateTimeFormat("en-CA", {
      day: "2-digit",
      hour: "2-digit",
      hour12: false,
      minute: "2-digit",
      month: "2-digit",
      timeZone: "Europe/Moscow",
      year: "numeric",
    }).formatToParts(new Date(scheduled));
    const moscowPart = (type: string) => moscowParts.find((part) => part.type === type)?.value ?? "";
    const expectedOrganizerDate = `${moscowPart("year")}-${moscowPart("month")}-${moscowPart("day")}`;
    const expectedOrganizerTime = `${moscowPart("hour")}:${moscowPart("minute")}`;
    const organizerDateInput = organizerMatchCard.locator('input[type="date"]');
    const organizerTimeInput = organizerMatchCard.locator('input[type="time"]');
    await expect(organizerDateInput).toBeVisible();
    await expect(organizerTimeInput).toBeVisible();
    await expect.poll(async () => [await organizerDateInput.inputValue(), await organizerTimeInput.inputValue()])
      .toEqual([expectedOrganizerDate, expectedOrganizerTime]);
    workflowCheckpoint = "bracket_match_card_lookup";
    const matchCard = organizerMatchCard;
    const homeScore = matchCard.getByLabel("Счет хозяев");
    const awayScore = matchCard.getByLabel("Счет гостей");
    const scoreSubmit = matchCard.locator(".match-controls").getByRole("button", { name: "ОК" });
    if (!usesLegacyTournamentUI) {
      await organizerPage.getByTestId("bracket-score-mode").click({ timeout: 15_000 });
      await matchCard.getByRole("button", { name: "Изменить счёт · Матч #1" }).click({ timeout: 15_000 });
      // The inline editor schedules focus on its first input in the next animation frame.
      workflowCheckpoint = "bracket_score_focus";
      await expect(homeScore).toBeFocused();
    }
    workflowCheckpoint = "bracket_home_score_fill";
    await homeScore.fill("1", { timeout: 15_000 });
    workflowCheckpoint = "bracket_away_score_fill";
    await awayScore.fill("0", { timeout: 15_000 });
    workflowCheckpoint = "bracket_score_ready";
    await expect(homeScore).toHaveValue("1");
    await expect(awayScore).toHaveValue("0");
    await expect(scoreSubmit).toBeVisible();
    await expect(scoreSubmit).toBeEnabled();

    // Keep the first POST even if its response arrives before the click resolves.
    const reportUrl = `${origin}/api/v1/tournaments/${slug}/matches/${match!.id}/report?return_bracket=summary`;
    const report: { request?: Request } = {};
    const captureReport = (request: Request) => {
      if (request.method() === "POST" && request.url() === reportUrl) report.request ??= request;
    };
    workflowCheckpoint = "match_report_click";
    organizerPage.on("request", captureReport);
    try {
      await scoreSubmit.click({ timeout: 15_000 });
      workflowCheckpoint = "match_report";
      workflowApiTrace.operation = "match_report";
      workflowApiTrace.stage = "request";
      workflowApiTrace.expectedStatus = 200;
      workflowApiTrace.actualStatus = "unavailable";
      await expect.poll(() => Boolean(report.request)).toBe(true);
    } finally {
      organizerPage.off("request", captureReport);
    }
    workflowCheckpoint = "match_report_response";
    const scoreRequest = report.request!;
    await expect.poll(() => scoreRequest.existingResponse() !== null || scoreRequest.failure() !== null).toBe(true);
    const scoreResponse = scoreRequest.existingResponse();
    if (!scoreResponse) throw new Error("Candidate match report failed before response headers.");
    workflowApiTrace.stage = "status";
    workflowApiTrace.actualStatus = safeHttpStatus(scoreResponse.status()) === "invalid"
      ? "unavailable"
      : scoreResponse.status();
    if (scoreResponse.status() !== 200) emitCandidateApiStatusDiagnostic(organizer, "match_report", 200, scoreResponse.status());
    expect(scoreResponse.status()).toBe(200);
    clearCandidateWorkflowApiTrace(workflowApiTrace);
    workflowCheckpoint = "match_report_ui";
    const scoreValues = matchCard.locator(usesLegacyTournamentUI ? ".match-frame .score-value" : ".score-value");
    await expect(scoreValues).toHaveText(["1", "0"]);
    await expect(matchCard.locator(".match-controls")).toHaveCount(0);
    await expect(organizerPage.getByTestId("bracket-score-mode")).toHaveCount(0);
    await expect(organizerPage.getByTestId("bracket-schedule-mode")).toHaveCount(0);
    await expect(matchCard.locator(".match-schedule-controls")).toHaveCount(0);
    workflowCheckpoint = "final_state";
    const finalTournament = await apiJson<{ status: string }>(organizer, "GET", `/tournaments/${slug}`, undefined, 200, "final_tournament_read");
    const finalBracket = await apiJson<{ matches: Array<{ id: string; status?: string; score_a?: number | null; score_b?: number | null; home_score?: number | null; away_score?: number | null }> }>(organizer, "GET", `/tournaments/${slug}/bracket?teams_view=summary`, undefined, 200, "final_bracket_read");
    const finalMatch = finalBracket.matches.find((item) => item.id === match!.id);
    expect(finalTournament.status).toBe("completed");
    expect(finalMatch?.status).toBe("completed");
    expect(finalMatch?.score_a ?? finalMatch?.home_score).toBe(1);
    expect(finalMatch?.score_b ?? finalMatch?.away_score).toBe(0);
    await assertNoOverflow(playerBracket);
    await assertNoOverflow(organizerPage);
  } catch (error) {
    primaryFailurePresent = true;
    emitCandidateWorkflowCheckpointDiagnostic(testInfo, workflowCheckpoint, workflowApiTrace, error);
    throw error;
  } finally {
    await candidateLifecycle.settleCandidateLifecycle(
      contexts,
      (context) => logout(context, cleanupFailures),
      assertPolicy,
      primaryFailurePresent,
      (failures) => {
        emitCandidateWorkflowCleanupDiagnostic(
          testInfo,
          primaryFailurePresent,
          failures.logout_failure_count,
          cleanupFailures,
        );
        emitCandidateLifecycleDiagnostic(
          testInfo,
          "user_workflow_cleanup",
          primaryFailurePresent,
          failures.logout_failure_count,
          failures.policy_failure_count,
          failures.close_failure_count,
        );
      },
    );
  }
});
