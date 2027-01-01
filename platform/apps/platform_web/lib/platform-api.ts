import { notifyPlatformUnauthorized } from "@/lib/auth-session-signal";
import { deadlockHeroes } from "@/lib/deadlock";
import { translate } from "@/lib/i18n";
import { cancelServerFetchResponse } from "@/lib/server-fetch-response";
import { tournamentDateLabels } from "@/lib/tournament-dates";
import {
  normalizeVisibility,
  ranks,
  registrationTimerLabel,
  sortRanksByStrengthDesc
} from "@/lib/tournament-model";
import type {
  Bracket,
  Match,
  PlayerProfile,
  Registration,
  Team,
  TeamMember,
  TournamentDetail,
  TournamentListQuery,
  TournamentPage,
  TournamentSchedule,
  TournamentStatus,
  TournamentSummary
} from "@/lib/types";
import type {
  PlatformDeadlockDreamSlot,
  PlatformHomeContent,
  PlatformMediaAccepted,
  PlatformMediaDeleteAccepted,
  PlatformMediaDescriptor,
  PlatformTournamentDeadlockAutoAssignmentJob,
  PlatformTournamentDeadlockAutoAssignmentState,
  PlatformTournamentDeadlockReadyCheckState,
  PlatformTournamentDeadlockReadyVote,
  PlatformTournamentInvite,
  PlatformStatsOverview,
  PlatformStatsRankBucket,
  PlatformTournamentScopedProfile,
  PlatformAdminRoster,
  PlatformAdminTournamentTestSession,
  PlatformUser
} from "@/lib/platform-types";

type ApiTournamentListItem = {
  id: string;
  slug: string;
  name: string;
  cover_url?: string | null;
  cover_media?: PlatformMediaDescriptor | null;
  organizer_user_id: string;
  organizer_display_name?: string | null;
  organizer_avatar_url?: string | null;
  organizer_avatar_media?: PlatformMediaDescriptor | null;
  starts_at?: string | null;
  ends_on?: string | null;
  registration_starts_at?: string | null;
  registration_closes_at?: string | null;
  // Detail-only responses may provide these schedule fallbacks; compact card
  // responses intentionally omit them.
  ready_check_starts_at?: string | null;
  captain_selection_starts_at?: string | null;
  status: string;
  visibility: string;
  allowed_ranks?: string[] | null;
  participant_count?: number | null;
  max_participants?: number | null;
  teams_count?: number | null;
  format_slug: string;
  current_user_participant_status?: string | null;
  current_user_team_id?: string | null;
  current_user_is_substitute?: boolean;
  state_version?: number | null;
  created_at: string;
};

type ApiTournamentDetail = ApiTournamentListItem & {
  description?: string | null;
  invite_code?: string | null;
  ready_check_ends_at?: string | null;
  match_format?: string | null;
  semifinal_format?: string | null;
  final_format?: string | null;
  state_version?: number | null;
};

type ApiRegistration = {
  id: string;
  user_id: string;
  display_name: string;
  entry_type: string;
  team_name?: string | null;
  status: string;
  created_at: string;
};

type ApiTournamentWorkspace = {
  tournament: ApiTournamentDetail;
  server_time: string;
  current_user?: PlatformUser | null;
  current_user_active_commitment?: {
    id: string;
    tournament_id: string;
    tournament_slug: string;
    tournament_name: string;
    assignment_run_id: string;
    team_id: string;
    team_name: string;
    activated_at: string;
  } | null;
  participants?: ApiRegistration[] | null;
  registration_preview?: { user_id: string; avatar_url: string | null }[];
  participants_available?: boolean | null;
  bracket?: ApiBracket | null;
  ready_check?: PlatformTournamentDeadlockReadyCheckState | null;
  auto_assignment?: PlatformTournamentDeadlockAutoAssignmentState | null;
  state_version?: number | null;
};

type SsrWorkspaceDiagnostics = {
  measureStage: <T>(stage: string, operation: () => Promise<T>) => Promise<T>;
};

type ApiTeamMember = {
  user_id: string;
  roles?: string[] | null;
  heroes?: string[] | null;
  handle?: string | null;
  display_name?: string | null;
  avatar_url?: string | null;
  rank?: string | null;
  subrank?: number | null;
  is_captain?: boolean | null;
  is_substitute?: boolean | null;
};

type ApiTeam = {
  id: string;
  name?: string | null;
  seed?: number | null;
  starter_strength?: number | null;
  starter_average_strength?: number | null;
  captain_id?: string | null;
  color?: string | null;
  emblem?: string | null;
  members?: ApiTeamMember[] | null;
};

type ApiMatch = {
  id: string;
  round_number?: number | null;
  match_order?: number | null;
  sequence_number?: number | null;
  team_a_id?: string | null;
  team_b_id?: string | null;
  home_label?: string | null;
  away_label?: string | null;
  score_a?: number | null;
  score_b?: number | null;
  home_score?: number | null;
  away_score?: number | null;
  winner_team_id?: string | null;
  winner_side?: string | null;
  home_source_match_id?: string | null;
  away_source_match_id?: string | null;
  status?: string | null;
  match_format?: string | null;
  ready?: boolean | null;
  scheduled_at?: string | null;
  round_scheduled_at?: string | null;
  schedule_override?: boolean;
};

type ApiBracket = {
  tournament_id?: string | null;
  status?: string | null;
  tournament_status?: string | null;
  revision?: number | null;
  can_manage?: boolean | null;
  capabilities?: ApiBracketCapabilities | null;
  teams?: ApiTeam[] | null;
  matches?: ApiMatch[] | null;
};

type ApiBracketCapabilities = {
  can_manage?: boolean | null;
  can_schedule_matches?: boolean | null;
  can_report_matches?: boolean | null;
};

type ApiPlayerProfile = {
  user_id?: string | null;
  id?: string;
  account_email?: string | null;
  handle?: string | null;
  display_name?: string | null;
  avatar_url?: string | null;
  banner_url?: string | null;
  banner_removed?: boolean;
  avatar_media?: PlatformMediaDescriptor | null;
  banner_media?: PlatformMediaDescriptor | null;
  rank?: string | null;
  subrank?: string | number | null;
  hours_range?: string | null;
  playtime?: string | null;
  roles?: string[] | null;
  hero_pool?: string[] | null;
  pool?: string[] | null;
  completion_percent?: number | null;
  contact_email?: string | null;
  region?: string | null;
  steam_id?: string | null;
  discord_account?: string | null;
  telegram_account?: string | null;
  show_discord?: boolean;
  show_telegram?: boolean;
  team_avatar_media?: PlatformMediaDescriptor | null;
  captain_team_name?: string | null;
};

type ApiPublicPlayerProfile = ApiPlayerProfile & {
  deadlock_profile?: ApiDeadlockProfile | null;
};

type ApiDeadlockProfile = {
  user_id: string;
  rank: string;
  subrank: number;
  playtime: string;
  roles: string[];
  pool: string[];
  captain_priority?: string | null;
};

type ApiDeadlockProfileUpdate = {
  rank: string;
  subrank: number;
  playtime: string;
  roles: string[];
  pool: string[];
  captain_priority: string;
};

type ApiStatsOverview = Partial<Omit<PlatformStatsOverview, "rank_distribution">> & {
  deadlock_rank_distribution?: unknown;
};

export type PlayerProfileUpdatePayload = {
  rank?: string | null;
  subrank?: string | null;
  hours_range?: string | null;
  roles?: string[];
  hero_pool?: string[];
  captain_preference?: Record<string, unknown>;
};

export type AccountProfileUpdatePayload = {
  display_name?: string | null;
  handle?: string | null;
  bio?: string | null;
  contact_email?: string | null;
  region?: string | null;
  discord_account?: string | null;
  telegram_account?: string | null;
  show_discord?: boolean;
  show_telegram?: boolean;
  captain_team_name?: string | null;
};

export type AccountSecurityUpdatePayload = {
  current_password: string;
  email?: string | null;
  new_password?: string | null;
};

export type TournamentCreatePayload = {
  title: string;
  description: string;
  cover_url?: string | null;
  visibility: "public" | "private";
  invite_code?: string | null;
  status: "registration_open" | "registration_closed";
  bracket_type: string;
  match_format: string;
  semifinal_format: string;
  final_format: string;
  participant_mode: string;
  allowed_rank_codes: string[];
  starts_at: string;
  ends_on: string;
  max_participants?: number | null;
  teams_count: number;
  schedule: {
    registration_starts_at: string | null;
    registration_closes_at: string;
    check_in_starts_at: string;
    teams_form_at: string;
    starts_at: string;
    timezone: string;
  };
};

export type TournamentInviteCodeAvailability = {
  code: string;
  available: boolean;
};

const serverApiBaseUrl = process.env.PLATFORM_API_BASE_URL
  ?? `${process.env.PLATFORM_API_INTERNAL_ORIGIN ?? "http://127.0.0.1:8010"}/api/v1`;
const apiBaseUrl = (
  process.env.NEXT_PUBLIC_PLATFORM_API_BASE_URL
  ?? (typeof window === "undefined" ? serverApiBaseUrl : "/api/v1")
).replace(/\/$/, "");
const csrfHeaderName = "X-CSRF-Token";
const unsafeRequestMethods = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export type PlatformRequestInit = RequestInit & {
  csrfPolicy?: "session-bound" | "origin-only";
};

let cachedCsrfToken: string | null = null;
let csrfTokenGeneration = 0;
let pendingCsrfTokenRequest: {
  controller: AbortController;
  promise: Promise<string | null>;
} | null = null;

export class PlatformApiError extends Error {
  status: number;
  retryAfterSeconds: number | null;
  retryAfterMs: number | null;
  code: string | null;
  retryable: boolean;

  constructor(
    message: string,
    status: number,
    retryAfterSeconds: number | null = null,
    options: {
      retryAfterMs?: number | null;
      code?: string | null;
      retryable?: boolean;
    } = {}
  ) {
    super(message);
    this.name = "PlatformApiError";
    this.status = status;
    this.retryAfterSeconds = retryAfterSeconds;
    this.retryAfterMs = options.retryAfterMs ?? null;
    this.code = options.code ?? null;
    this.retryable = options.retryable ?? false;
  }
}

async function platformFetch(
  input: string | URL,
  init: PlatformRequestInit = {}
): Promise<Response> {
  const { csrfPolicy = "session-bound", ...requestInit } = init;
  const method = (requestInit.method ?? "GET").toUpperCase();
  const headers = new Headers(requestInit.headers);
  const shouldProtectRequest = (
    typeof window !== "undefined"
    && unsafeRequestMethods.has(method)
    && requestInit.credentials !== "omit"
    && csrfPolicy === "session-bound"
    && !headers.has(csrfHeaderName)
  );

  let sentCsrfToken: string | null = null;
  const generation = csrfTokenGeneration;
  if (shouldProtectRequest) {
    const token = await getPlatformCsrfToken();
    if (generation !== csrfTokenGeneration) {
      throw new DOMException("Session changed", "AbortError");
    }
    if (token) {
      headers.set(csrfHeaderName, token);
      sentCsrfToken = token;
    }
  }

  const response = await fetch(input, { ...requestInit, headers });
  if (response.status === 401) {
    await handleUnauthorizedResponse(response, generation, requestInit.signal);
    return response;
  }
  if (generation === csrfTokenGeneration) {
    rememberIssuedCsrfToken(response);
  }

  const csrfTokenWasRejected = shouldProtectRequest
    && Boolean(sentCsrfToken)
    && await isRejectedCsrfToken(response);
  if (
    !csrfTokenWasRejected
    || generation !== csrfTokenGeneration
    || !canReplayRequestBody(requestInit.body)
    || requestInit.signal?.aborted
  ) {
    if (csrfTokenWasRejected && sentCsrfToken && generation === csrfTokenGeneration) {
      invalidateRejectedCsrfToken(sentCsrfToken);
    }
    return response;
  }

  const freshToken = await refreshPlatformCsrfToken(sentCsrfToken as string);
  if (!freshToken || generation !== csrfTokenGeneration) {
    return response;
  }

  const retryHeaders = new Headers(headers);
  retryHeaders.set(csrfHeaderName, freshToken);
  const retryResponse = await fetch(input, { ...requestInit, headers: retryHeaders });
  if (retryResponse.status === 401) {
    await handleUnauthorizedResponse(retryResponse, generation, requestInit.signal);
    return retryResponse;
  }
  if (generation === csrfTokenGeneration) {
    rememberIssuedCsrfToken(retryResponse);
  }
  if (await isRejectedCsrfToken(retryResponse) && generation === csrfTokenGeneration) {
    invalidateRejectedCsrfToken(freshToken);
  }
  return retryResponse;
}

export async function prewarmPlatformCsrfToken(): Promise<void> {
  try {
    await getPlatformCsrfToken();
  } catch {
    // Intent is speculative. A subsequent action can start a fresh request.
  }
}

async function getPlatformCsrfToken(): Promise<string | null> {
  if (typeof window === "undefined") {
    return null;
  }
  if (cachedCsrfToken) {
    return cachedCsrfToken;
  }
  if (pendingCsrfTokenRequest) {
    return pendingCsrfTokenRequest.promise;
  }

  const requestGeneration = csrfTokenGeneration;
  const controller = new AbortController();
  const request = (async () => {
    const response = await fetch(`${apiBaseUrl}/auth/csrf`, {
      headers: { Accept: "application/json" },
      credentials: "include",
      cache: "no-store",
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5_000)])
    });
    if (response.status === 401 || response.status === 403) {
      return null;
    }
    if (!response.ok) {
      throw new PlatformApiError(
        response.statusText || "Не удалось подготовить защищённый запрос.",
        response.status
      );
    }

    const payload = await response.json() as { csrf_token?: unknown };
    if (typeof payload.csrf_token !== "string" || payload.csrf_token.length < 32) {
      throw new PlatformApiError("Сервер вернул некорректный CSRF-токен.", response.status);
    }
    if (requestGeneration === csrfTokenGeneration) {
      cachedCsrfToken = payload.csrf_token;
    }
    return payload.csrf_token;
  })();
  pendingCsrfTokenRequest = { controller, promise: request };

  try {
    return await request;
  } finally {
    if (pendingCsrfTokenRequest?.promise === request) {
      pendingCsrfTokenRequest = null;
    }
  }
}

export function resetPlatformCsrfToken(): void {
  cachedCsrfToken = null;
  csrfTokenGeneration += 1;
  pendingCsrfTokenRequest?.controller.abort();
  pendingCsrfTokenRequest = null;
}

function rememberIssuedCsrfToken(response: Response): void {
  if (typeof window === "undefined") {
    return;
  }
  const issuedToken = response.headers.get(csrfHeaderName)?.trim() ?? "";
  if (issuedToken.length < 32 || issuedToken.length > 128 || issuedToken === cachedCsrfToken) {
    return;
  }
  resetPlatformCsrfToken();
  cachedCsrfToken = issuedToken;
}

async function handleUnauthorizedResponse(
  response: Response,
  generation: number,
  signal?: AbortSignal | null
): Promise<void> {
  if (generation !== csrfTokenGeneration || signal?.aborted) return;
  let detail = "";
  try {
    const payload = await response.clone().json() as { detail?: unknown };
    detail = typeof payload.detail === "string" ? payload.detail : "";
  } catch {
    // A non-JSON 401 is not enough evidence to discard a known client session.
  }
  // Login or a newer user refresh can supersede this response during parsing.
  if (generation !== csrfTokenGeneration || signal?.aborted) return;
  resetPlatformCsrfToken();
  notifyPlatformUnauthorized(detail);
}

function invalidateRejectedCsrfToken(rejectedToken: string): void {
  if (cachedCsrfToken !== rejectedToken) {
    return;
  }
  // Concurrent rejections in this session can join the same refresh.
  cachedCsrfToken = null;
}

async function refreshPlatformCsrfToken(rejectedToken: string): Promise<string | null> {
  if (cachedCsrfToken && cachedCsrfToken !== rejectedToken) {
    return cachedCsrfToken;
  }
  if (pendingCsrfTokenRequest) {
    return pendingCsrfTokenRequest.promise;
  }
  invalidateRejectedCsrfToken(rejectedToken);
  return getPlatformCsrfToken();
}

async function isRejectedCsrfToken(response: Response): Promise<boolean> {
  if (response.status !== 403) {
    return false;
  }
  try {
    const payload = await response.clone().json() as { detail?: unknown };
    return payload.detail === "CSRF token is missing or invalid.";
  } catch {
    return false;
  }
}

function canReplayRequestBody(body: BodyInit | null | undefined): boolean {
  if (body === undefined || body === null || typeof body === "string") {
    return true;
  }
  return (
    body instanceof URLSearchParams
    || body instanceof FormData
    || body instanceof Blob
    || body instanceof ArrayBuffer
    || ArrayBuffer.isView(body)
  );
}

export async function platformApiRequest<T>(
  path: string,
  init: PlatformRequestInit = {}
): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (!headers.has("Accept")) {
    headers.set("Accept", "application/json");
  }

  const response = await platformFetch(platformApiUrl(path), {
    ...init,
    headers,
    credentials: init.credentials ?? "include",
    cache: init.cache ?? "no-store"
  });

  if (!response.ok) {
    let detail = response.statusText;
    let errorCode: string | null = null;
    let retryable = false;
    let retryAfterMs: number | null = null;
    try {
      const payload = await response.json() as {
        detail?: unknown;
        code?: unknown;
        retryable?: unknown;
        retry_after_ms?: unknown;
      };
      detail = apiErrorDetail(payload.detail) || detail;
      errorCode = typeof payload.code === "string" ? payload.code : null;
      retryable = payload.retryable === true;
      retryAfterMs = finiteNonNegativeNumber(payload.retry_after_ms);
    } catch {
      detail = detail || "Platform request failed.";
    }
    const retryAfterHeader = response.headers.get("Retry-After");
    const retryAfterSeconds = retryAfterHeader && /^\d+$/u.test(retryAfterHeader)
      ? Number(retryAfterHeader)
      : null;
    throw new PlatformApiError(detail, response.status, retryAfterSeconds, {
      code: errorCode,
      retryable,
      retryAfterMs,
    });
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return await response.json() as T;
}

export type PlatformApiPage<T> = {
  items: T[];
  total: number;
  limit: number;
  offset: number;
  hasMore: boolean;
};

export async function platformApiPageRequest<T>(
  path: string,
  init: RequestInit = {}
): Promise<PlatformApiPage<T>> {
  const headers = new Headers(init.headers);
  if (!headers.has("Accept")) {
    headers.set("Accept", "application/json");
  }

  const response = await platformFetch(platformApiUrl(path), {
    ...init,
    headers,
    credentials: "include",
    cache: init.cache ?? "no-store"
  });

  if (!response.ok) {
    let detail = response.statusText;
    try {
      const payload = await response.json() as { detail?: unknown };
      detail = apiErrorDetail(payload.detail) || detail;
    } catch {
      detail = detail || "Platform request failed.";
    }
    throw new PlatformApiError(detail, response.status);
  }

  const payload = await response.json() as T[];
  const items = Array.isArray(payload) ? payload : [];
  const total = headerInteger(response.headers, "X-Total-Count") ?? items.length;
  const limit = headerInteger(response.headers, "X-Limit") ?? items.length;
  const offset = headerInteger(response.headers, "X-Offset") ?? 0;
  const hasMoreHeader = response.headers.get("X-Has-More");

  return {
    items,
    total,
    limit,
    offset,
    hasMore: hasMoreHeader === null
      ? offset + items.length < total
      : hasMoreHeader.toLowerCase() === "true"
  };
}

export async function platformApiDownload(
  path: string,
  fallbackFilename: string,
  init: RequestInit = {}
): Promise<{ blob: Blob; filename: string }> {
  const headers = new Headers(init.headers);
  if (!headers.has("Accept")) headers.set("Accept", "application/octet-stream, application/json, text/csv");
  const response = await platformFetch(platformApiUrl(path), {
    ...init,
    headers,
    credentials: "include",
    cache: init.cache ?? "no-store"
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const payload = await response.json() as { detail?: unknown };
      detail = apiErrorDetail(payload.detail) || detail;
    } catch {
      detail = detail || "Platform request failed.";
    }
    throw new PlatformApiError(detail, response.status);
  }
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const filename = /filename="([A-Za-z0-9._-]+)"/u.exec(disposition)?.[1] ?? fallbackFilename;
  return { blob: await response.blob(), filename };
}

export type AdminRosterMutationOperation =
  | "add-player"
  | "remove-player"
  | "move-player"
  | "replace-player"
  | "change-captain";

export async function getAdminTournamentRoster(
  slug: string,
  signal?: AbortSignal
): Promise<PlatformAdminRoster> {
  return platformApiRequest<PlatformAdminRoster>(
    `/admin/tournaments/${encodeURIComponent(slug)}/roster`,
    { signal }
  );
}

export async function mutateAdminTournamentRoster(
  slug: string,
  operation: AdminRosterMutationOperation,
  payload: Record<string, unknown>,
  signal?: AbortSignal
): Promise<PlatformAdminRoster> {
  return platformApiRequest<PlatformAdminRoster>(
    `/admin/tournaments/${encodeURIComponent(slug)}/roster/${operation}`,
    {
      method: "POST",
      headers: {
        "Idempotency-Key": globalThis.crypto.randomUUID()
      },
      body: JSON.stringify(payload),
      signal
    }
  );
}

export type AdminTournamentTestMutation = "players" | "ready-check/start" | "ready-check/close" | "teams/generate";

export function getAdminTournamentTests(signal?: AbortSignal): Promise<PlatformAdminTournamentTestSession[]> {
  return platformApiRequest<PlatformAdminTournamentTestSession[]>("/admin/tournament-tests", { signal });
}

export function createAdminTournamentTest(
  payload: { name: string; visibility: "public" | "invite_only"; format_slug: "solo" },
  idempotencyKey: string
): Promise<PlatformAdminTournamentTestSession> {
  return platformApiRequest<PlatformAdminTournamentTestSession>("/admin/tournament-tests", {
    method: "POST",
    headers: { "Idempotency-Key": idempotencyKey },
    body: JSON.stringify(payload)
  });
}

export function mutateAdminTournamentTest(
  fixtureId: string,
  operation: AdminTournamentTestMutation,
  payload: Record<string, unknown>,
  idempotencyKey: string
): Promise<PlatformAdminTournamentTestSession> {
  return platformApiRequest<PlatformAdminTournamentTestSession>(
    `/admin/tournament-tests/${encodeURIComponent(fixtureId)}/${operation}`,
    { method: "POST", headers: { "Idempotency-Key": idempotencyKey }, body: JSON.stringify(payload) }
  );
}

export function deleteAdminTournamentTest(fixtureId: string, confirmationName: string, idempotencyKey: string): Promise<void> {
  return platformApiRequest<void>(`/admin/tournament-tests/${encodeURIComponent(fixtureId)}`, {
    method: "DELETE",
    headers: { "Idempotency-Key": idempotencyKey },
    body: JSON.stringify({ confirmation_name: confirmationName })
  });
}

export function platformApiUrl(path: string): string {
  const normalizedPath = path.startsWith("/") ? path : `/${path}`;
  return `${apiBaseUrl}${normalizedPath}`;
}

function apiErrorDetail(detail: unknown): string {
  if (typeof detail === "string") {
    return detail;
  }
  if (detail && typeof detail === "object") {
    const structured = detail as { message?: unknown; detail?: unknown };
    if (typeof structured.message === "string") {
      return structured.message;
    }
    return apiErrorDetail(structured.detail);
  }
  return "";
}

function finiteNonNegativeNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : null;
}

const tournamentConflictKeys = new Map([
  ["The dependent match has already started. Reopen it before changing this result.", "bracket.scoreLocked"],
  ["Bracket changed in another session. Refresh it and retry.", "bracket.stale"],
  ["Match start time must be in the future.", "bracket.invalidSchedule"],
  ["A later-round match cannot start before its source matches.", "bracket.invalidSchedule"],
  ["A source match cannot start after a dependent match.", "bracket.invalidSchedule"],
  ["The new dates overlap another active team commitment.", "admin.new.datesConflict"],
  ["The tournament dates overlap another active team commitment.", "admin.new.datesConflict"],
  ["The tournament cannot be reopened because of an overlapping team commitment.", "admin.new.reopenConflict"],
  ["The selected player has an overlapping team commitment.", "admin.new.playerConflict"],
  ["The selected player needs a confirmed Ready Check profile for this roster.", "admin.new.playerMissingProfile"],
  ["The roster has an overlapping team commitment.", "tournament.rosterConflict"],
  ["The result cannot be reopened because of an overlapping team commitment.", "tournament.resultConflict"]
]);

const readyCheckErrorKeys = new Map([
  ["Deadlock ready-check is already closed.", "deadlock.readyCheckClosed"],
  ["Deadlock ready-check is already active.", "admin.test.stageReadyActive"],
  ["Ready Check requires both starts_at and ends_at.", "tournament.readyInvalidWindow"],
  ["No participants are available for ready-check.", "tournament.readyUnavailable"],
  ["Ready Check has not started yet.", "tournament.readyNotStarted"],
  ["Ready Check has ended.", "deadlock.readyCheckClosed"],
  ["Deadlock ready-check is not active.", "tournament.readyUnavailable"],
  ["Deadlock ready-check is no longer active.", "deadlock.readyCheckClosed"],
  ["This tournament has no scheduled Ready Check window.", "tournament.readyUnavailable"],
  ["This tournament has an invalid Ready Check window.", "tournament.readyInvalidWindow"],
  ["An administrator must start Ready Check for this test tournament.", "tournament.readyNotStarted"],
  ["No participants are available for Ready Check.", "tournament.readyUnavailable"],
  ["Only joined participants can vote in deadlock ready-check.", "deadlock.joinForReadyCheck"],
  ["You are not eligible for the active ready-check.", "tournament.readyNotEligible"],
  ["Complete your Deadlock profile before confirming ready status.", "info.guide.profile.title"]
]);
for (const action of ["Deadlock ready-check", "Deadlock ready-check voting", "Deadlock ready-check closure"]) {
  readyCheckErrorKeys.set(`${action} is unavailable after a Deadlock roster is locked.`, "deadlock.lockedHandoffReady");
  readyCheckErrorKeys.set(`${action} is available only after registration is closed.`, "deadlock.readyStageClosed");
  readyCheckErrorKeys.set(`${action} is unavailable after the tournament has started.`, "deadlock.readyCheckClosed");
}

export function platformApiMessage(error: unknown, fallback: string, conflictFallback?: string): string {
  if (error instanceof PlatformApiError) {
    const readyKey = readyCheckErrorKeys.get(error.message);
    if (readyKey) return translate(readyKey);
    if (error.status === 409) {
      const staged = /^Completed matches in round (\d+) cannot be reset while round (\d+) matches already exist\. Delete later-round matches first\.$/u.exec(error.message);
      if (staged) return translate("bracket.laterRoundExists", { current: staged[1], latest: staged[2] });
      const key = tournamentConflictKeys.get(error.message);
      return key ? translate(key) : conflictFallback ?? error.message;
    }
    return error.message;
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}

export function getPublicHomeContent(): Promise<PlatformHomeContent> {
  return platformApiRequest<PlatformHomeContent>("/content/home", {
    credentials: "omit",
    cache: "no-store",
    signal: AbortSignal.timeout(5_000)
  });
}

type TournamentPageRequestOptions = { signal?: AbortSignal };

export type TournamentWorkspaceRequestOptions = {
  participantsLimit?: number;
  workspaceView?: "detail" | "bracket" | "bracket_summary" | "bracket_board";
  includeCurrentUser?: boolean;
  inviteCode?: string;
  signal?: AbortSignal;
  ssrDiagnostics?: SsrWorkspaceDiagnostics;
};

export type TournamentWorkspace = {
  tournament: TournamentDetail;
  currentUser: PlatformUser | null;
};

const tournamentInviteCodePattern = /^[A-Z0-9]{10,24}$/u;

export function normalizeTournamentInviteCode(value: unknown): string | undefined {
  if (typeof value !== "string") {
    return undefined;
  }
  const normalized = value.trim().toUpperCase();
  return tournamentInviteCodePattern.test(normalized) ? normalized : undefined;
}

export async function getTournamentSummaries(
  query: TournamentListQuery = {},
  options: TournamentPageRequestOptions = {}
): Promise<TournamentPage> {
  return requestTournamentPage("/tournaments", query, options);
}

export async function getMyTournamentSummaries(
  query: TournamentListQuery = {},
  options: TournamentPageRequestOptions = {}
): Promise<TournamentPage> {
  return requestTournamentPage("/tournaments/mine", query, options);
}

async function requestTournamentPage(
  path: string,
  query: TournamentListQuery,
  options: TournamentPageRequestOptions = {}
): Promise<TournamentPage> {
  const limit = query.limit ?? 9;
  const params = new URLSearchParams({ limit: String(limit) });
  if (query.cursor) {
    params.set("cursor", query.cursor);
  }
  const search = query.search?.trim();
  if (search) {
    params.set("search", search);
  }
  if (query.scope) {
    params.set("scope", query.scope);
  }
  if (query.status) {
    params.set("status", query.status);
  }
  if (query.rank) {
    params.append("rank", rankCodeToApiName(query.rank));
  }
  if (query.dateSort) {
    params.set("date_sort", query.dateSort);
  }

  const anonymousServerRead = path === "/tournaments" && typeof window === "undefined";
  const response = await platformFetch(`${apiBaseUrl}${path}?${params.toString()}`, {
    headers: { accept: "application/json" },
    credentials: anonymousServerRead ? "omit" : "include",
    cache: !anonymousServerRead && path === "/tournaments" ? "default" : "no-store",
    signal: options.signal
  });

  if (!response.ok) {
    let detail = response.statusText;
    try {
      const payload = await response.json() as { detail?: string };
      detail = payload.detail || detail;
    } catch {
      detail = detail || "Platform request failed.";
    }
    throw new PlatformApiError(detail, response.status);
  }

  const payload = await response.json() as ApiTournamentListItem[];
  const items = payload.map(mapTournamentSummary);
  const responseLimit = headerInteger(response.headers, "X-Limit") ?? limit;
  const hasMoreHeader = response.headers.get("X-Has-More");
  const nextCursor = response.headers.get("X-Next-Cursor") || null;

  return {
    items,
    limit: responseLimit,
    hasMore: hasMoreHeader === null
      ? nextCursor !== null
      : hasMoreHeader.toLowerCase() === "true" && nextCursor !== null,
    nextCursor
  };
}

function headerInteger(headers: Headers, name: string): number | null {
  const rawValue = headers.get(name);
  if (rawValue === null) {
    return null;
  }
  const value = Number.parseInt(rawValue, 10);
  return Number.isFinite(value) && value >= 0 ? value : null;
}


export async function getTournamentWorkspace(
  slug: string,
  requestHeaders: HeadersInit = {},
  options: TournamentWorkspaceRequestOptions = {}
): Promise<TournamentWorkspace | null> {
  const serverRequest = typeof window === "undefined";
  const serverFetchController = serverRequest ? new AbortController() : null;
  const fetchSignal = serverFetchController
    ? options.signal
      ? AbortSignal.any([options.signal, serverFetchController.signal])
      : serverFetchController.signal
    : options.signal;
  const headers = new Headers(requestHeaders);
  headers.set("accept", "application/json");
  const participantsLimit = Math.max(0, options.participantsLimit ?? 25);
  const params = new URLSearchParams({
    participants_limit: String(participantsLimit),
    participants_offset: "0",
    workspace_view: options.workspaceView ?? "bracket"
  });
  if (options.workspaceView === "detail") params.set("teams_view", "summary");
  if (options.includeCurrentUser !== undefined) {
    params.set("include_current_user", String(options.includeCurrentUser));
  }
  const inviteCode = normalizeTournamentInviteCode(options.inviteCode);
  if (inviteCode) {
    params.set("invite_code", inviteCode);
  }

  const loadWorkspace = async () => {
    const fetchWorkspace = () => platformFetch(
      `${apiBaseUrl}/tournaments/${slug}/workspace?${params.toString()}`,
      {
        headers,
        credentials: "include",
        cache: "no-store",
        signal: fetchSignal
      }
    );
    const response = options.ssrDiagnostics
      ? await options.ssrDiagnostics.measureStage("workspace_http_fetch", fetchWorkspace)
      : await fetchWorkspace();
    if (response.status === 404) {
      if (serverFetchController) {
        cancelServerFetchResponse(response, serverFetchController);
      } else {
        await cancelResponseBody(response);
      }
      return null;
    }
    if (!response.ok) {
      if (serverFetchController) {
        cancelServerFetchResponse(response, serverFetchController);
      } else {
        await cancelResponseBody(response);
      }
      throw new PlatformApiError(response.statusText || "Failed to load tournament.", response.status);
    }

    const workspace = options.ssrDiagnostics
      ? await options.ssrDiagnostics.measureStage(
        "workspace_body_parse",
        async () => await response.json() as ApiTournamentWorkspace
      )
      : await response.json() as ApiTournamentWorkspace;
    const projectWorkspace = async () => {
      const registrations = workspace.participants_available
        ? dedupeRegistrations((workspace.participants ?? []).map(mapRegistration))
        : [];
      const assignmentState = workspace.auto_assignment ?? null;
      const activeCommitment = workspace.current_user_active_commitment ?? null;
      return {
        tournament: mapTournamentDetail(
          workspace.tournament,
          registrations,
          workspace.bracket ? mapBracket(workspace.bracket) : null,
          {
            serverTime: workspace.server_time,
            registrationPreview: workspace.participants_available
              ? workspace.registration_preview?.map(({ user_id, avatar_url }) => ({
                userId: user_id, avatarUrl: avatar_url
              }))
              : undefined,
            readyCheckState: workspace.ready_check ?? null,
            publishedTeamsCount: assignmentState?.published_run?.teams.length,
            deadlockAssignment: assignmentState?.published_run ?? assignmentState?.latest_run ?? null,
            activeCommitment: activeCommitment
              ? {
                  id: activeCommitment.id,
                  tournamentId: activeCommitment.tournament_id,
                  tournamentSlug: activeCommitment.tournament_slug,
                  tournamentName: activeCommitment.tournament_name,
                  assignmentRunId: activeCommitment.assignment_run_id,
                  teamId: activeCommitment.team_id,
                  teamName: activeCommitment.team_name,
                  activatedAt: activeCommitment.activated_at
                }
              : null
          }
        ),
        currentUser: workspace.current_user ?? null
      };
    };
    return options.ssrDiagnostics
      ? options.ssrDiagnostics.measureStage("workspace_projection", projectWorkspace)
      : projectWorkspace();
  };

  return loadWorkspace();
}

async function cancelResponseBody(response: Response): Promise<void> {
  try {
    await response.body?.cancel();
  } catch {
    // Preserve the original upstream status/error while releasing the read slot.
  }
}

export async function getPlatformStatsOverview(): Promise<PlatformStatsOverview> {
  const response = await platformFetch(`${apiBaseUrl}/stats/overview`, {
    headers: { accept: "application/json" },
    next: { revalidate: 60 }
  });
  if (!response.ok) {
    throw new PlatformApiError(response.statusText || "Failed to load platform stats.", response.status);
  }
  return mapStatsOverview(await response.json() as ApiStatsOverview);
}

export async function getCurrentPlayerProfile(
  requestHeaders: HeadersInit = {},
  signal?: AbortSignal
): Promise<PlayerProfile | null> {
  const headers = new Headers(requestHeaders);
  headers.set("accept", "application/json");

  const options = {
    headers,
    credentials: "include",
    cache: "no-store",
    signal
  } as const;
  const [response, deadlockProfile] = await Promise.all([
    platformFetch(`${apiBaseUrl}/profiles/me`, options),
    platformFetch(`${apiBaseUrl}/profiles/me/deadlock`, options)
      .then(async (result) => result.ok ? await result.json() as ApiDeadlockProfile : null)
      .catch(() => null)
  ]);
  signal?.throwIfAborted();
  if (response.status === 401 || response.status === 403) {
    return null;
  }
  if (!response.ok) {
    throw new PlatformApiError(
      response.statusText || "Failed to load current profile.",
      response.status
    );
  }

  const profile = await response.json() as ApiPlayerProfile;
  const owner = profile.user_id ?? profile.id;
  return mapPlayerProfile(profile, deadlockProfile?.user_id && deadlockProfile.user_id !== owner ? null : deadlockProfile);
}

export async function getPublicPlayerProfile(handle: string): Promise<PlayerProfile | null> {
  try {
    const profile = await platformApiRequest<ApiPublicPlayerProfile>(
      `/profiles/public/${encodeURIComponent(handle)}`
    );
    return mapPlayerProfile(profile, profile.deadlock_profile ?? null, "public");
  } catch (error) {
    if (error instanceof PlatformApiError && error.status === 404) {
      return null;
    }
    throw error;
  }
}

export async function getTournamentPlayerProfile(
  slug: string,
  userId: string,
  requestHeaders: HeadersInit = {},
  signal?: AbortSignal
): Promise<PlayerProfile | null> {
  const headers = new Headers(requestHeaders);
  headers.set("accept", "application/json");
  const response = await platformFetch(
    `${apiBaseUrl}/tournaments/${encodeURIComponent(slug)}/profiles/${encodeURIComponent(userId)}`,
    {
      signal,
      headers,
      credentials: "include",
      cache: "no-store"
    }
  );
  if ([401, 403, 404, 409].includes(response.status)) {
    return null;
  }
  if (!response.ok) {
    throw new PlatformApiError(response.statusText || "Failed to load tournament profile.", response.status);
  }
  const payload = await response.json() as PlatformTournamentScopedProfile;
  return {
    ...mapPlayerProfile(payload.profile, payload.deadlock_profile ?? null, "tournament"),
    gameplayFrozen: payload.gameplay_frozen === true
  };
}

export async function updateCurrentPlayerProfile(
  payload: PlayerProfileUpdatePayload
): Promise<PlayerProfile | null> {
  const response = await platformFetch(`${apiBaseUrl}/profiles/me/deadlock`, {
    method: "PUT",
    headers: {
      accept: "application/json",
      "content-type": "application/json"
    },
    credentials: "include",
    body: JSON.stringify(mapDeadlockProfileUpdatePayload(payload)),
    cache: "no-store"
  });
  if (!response.ok) {
    return null;
  }

  return getCurrentPlayerProfile();
}

export function profileMutationHeaders(ownerId: string) {
  return { "X-Profile-Owner": ownerId };
}

export function profileMutationMessage(error: unknown, fallbackKey: string): string {
  if (error instanceof PlatformApiError) {
    if (error.status === 409 && error.message === "Profile owner changed. Reload the page before saving.") {
      return translate("profile.ownerChanged");
    }
    if (error.status === 429) return translate("profile.saveRateLimited");
    if (error.status === 422) return translate("profile.invalidData");
    if (/[а-яё]/iu.test(error.message)) return error.message;
  }
  return translate(fallbackKey);
}

export async function updateCurrentAccountProfile(ownerId: string, payload: AccountProfileUpdatePayload): Promise<PlayerProfile> {
  const profile = await platformApiRequest<ApiPlayerProfile>("/profiles/me", {
    method: "PUT",
    headers: profileMutationHeaders(ownerId),
    keepalive: true,
    body: JSON.stringify(payload),
  });
  return mapPlayerProfile(profile);
}

export type ProfileMediaKind = "avatar" | "banner" | "team-avatar";

export async function uploadCurrentProfileMedia(ownerId: string, kind: ProfileMediaKind, file: File): Promise<PlatformMediaAccepted> {
  const body = new FormData();
  body.append("file", file);
  return platformApiRequest<PlatformMediaAccepted>(`/profiles/me/${kind}`, {
    headers: profileMutationHeaders(ownerId),
    method: "POST",
    body,
  });
}

export async function deleteCurrentProfileMedia(ownerId: string, kind: ProfileMediaKind): Promise<PlatformMediaDeleteAccepted> {
  return platformApiRequest<PlatformMediaDeleteAccepted>(`/profiles/me/${kind}`, {
    headers: profileMutationHeaders(ownerId),
    method: "DELETE"
  });
}

export async function waitForOwnedMedia(
  assetId: string,
  options: {
    initialDelayMs?: number;
    maxAttempts?: number;
    maxDelayMs?: number;
    onStatus?: (descriptor: PlatformMediaDescriptor) => void;
    signal?: AbortSignal;
  } = {}
): Promise<PlatformMediaDescriptor> {
  const maxAttempts = Math.min(20, Math.max(1, options.maxAttempts ?? 10));
  const maxDelayMs = Math.min(4_000, Math.max(100, options.maxDelayMs ?? 2_000));
  let delayMs = Math.min(maxDelayMs, Math.max(0, options.initialDelayMs ?? 300));
  let descriptor: PlatformMediaDescriptor | null = null;

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    descriptor = await platformApiRequest<PlatformMediaDescriptor>(
      `/media/${encodeURIComponent(assetId)}/status`,
      { signal: options.signal }
    );
    options.onStatus?.(descriptor);
    if (!["pending", "processing"].includes(descriptor.status) || attempt === maxAttempts - 1) {
      return descriptor;
    }
    await abortableDelay(delayMs, options.signal);
    delayMs = Math.min(maxDelayMs, Math.max(100, Math.round(delayMs * 1.6)));
  }

  if (!descriptor) {
    throw new PlatformApiError("Не удалось получить состояние изображения.", 503);
  }
  return descriptor;
}

function abortableDelay(milliseconds: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(new DOMException("Request aborted.", "AbortError"));
  }
  return new Promise((resolve, reject) => {
    const timeout = window.setTimeout(resolve, milliseconds);
    signal?.addEventListener("abort", () => {
      window.clearTimeout(timeout);
      reject(new DOMException("Request aborted.", "AbortError"));
    }, { once: true });
  });
}

export async function updateCurrentAccountSecurity(
  payload: AccountSecurityUpdatePayload
): Promise<PlatformUser> {
  return platformApiRequest<PlatformUser>("/auth/account", {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function getCurrentDreamSlots(): Promise<PlatformDeadlockDreamSlot[]> {
  return platformApiRequest<PlatformDeadlockDreamSlot[]>("/profiles/me/deadlock/dream-slots");
}

export async function updateCurrentDreamSlots(slots: PlatformDeadlockDreamSlot[]): Promise<PlatformDeadlockDreamSlot[]> {
  return platformApiRequest<PlatformDeadlockDreamSlot[]>("/profiles/me/deadlock/dream-slots", {
    method: "PUT",
    body: JSON.stringify({
      slots: slots.map((slot) => ({
        slot_number: slot.slot_number,
        allowed_roles: slot.allowed_roles,
        desired_heroes: slot.desired_heroes
      }))
    })
  });
}

export async function createTournament(
  _actorUserId: string,
  payload: TournamentCreatePayload
): Promise<{ slug: string } | null> {
  const tournament = await platformApiRequest<ApiTournamentDetail>("/tournaments", {
    method: "POST",
    headers: {
      accept: "application/json",
      "content-type": "application/json"
    },
    body: JSON.stringify(mapCreatePayload(payload)),
    cache: "no-store"
  });
  return { slug: tournament.slug };
}

export async function suggestTournamentInviteCode(): Promise<TournamentInviteCodeAvailability> {
  return platformApiRequest<TournamentInviteCodeAvailability>("/tournaments/invites/suggest-code");
}

export async function getOrganizerInvite(slug: string, tournamentId: string, signal: AbortSignal) {
  const invites = await platformApiRequest<PlatformTournamentInvite[]>(
    `/tournaments/${encodeURIComponent(slug)}/invites`, { signal }
  );
  // The organizer endpoint returns newest first. Keep management metadata out of the workspace.
  const invite = invites.find((item) => item.tournament_id === tournamentId && item.is_active
    && !item.revoked_at && (item.expires_at === null || Date.parse(item.expires_at) > Date.now())
    && tournamentInviteCodePattern.test(item.code));
  return invite ? { code: invite.code, expiresAt: invite.expires_at } : null;
}

export async function checkTournamentInviteCode(code: string): Promise<TournamentInviteCodeAvailability> {
  return platformApiRequest<TournamentInviteCodeAvailability>(
    `/tournaments/invites/code-status?code=${encodeURIComponent(code)}`
  );
}

export async function uploadTournamentBanner(slug: string, file: File): Promise<PlatformMediaAccepted> {
  const formData = new FormData();
  formData.append("file", file);

  return platformApiRequest<PlatformMediaAccepted>(`/tournaments/${encodeURIComponent(slug)}/banner`, {
    method: "POST",
    body: formData
  });
}

export async function deleteTournamentBanner(slug: string): Promise<PlatformMediaDeleteAccepted> {
  return platformApiRequest<PlatformMediaDeleteAccepted>(`/tournaments/${encodeURIComponent(slug)}/banner`, {
    method: "DELETE"
  });
}

export async function registerForTournament(
  slug: string,
  inviteCode?: string | null,
  signal?: AbortSignal
): Promise<Registration | null> {
  const response = await platformFetch(`${apiBaseUrl}/tournaments/${slug}/join`, {
    method: "POST",
    headers: {
      accept: "application/json",
      "content-type": "application/json"
    },
    credentials: "include",
    body: JSON.stringify({ entry_type: "solo", team_name: null, invite_code: inviteCode ?? null }),
    cache: "no-store",
    signal
  });
  if (!response.ok) {
    return null;
  }
  return mapRegistration(await response.json() as ApiRegistration);
}

export async function leaveTournament(slug: string, signal?: AbortSignal): Promise<boolean> {
  const response = await platformFetch(`${apiBaseUrl}/tournaments/${slug}/join`, {
    method: "DELETE",
    headers: { accept: "application/json" },
    credentials: "include",
    cache: "no-store",
    signal
  });
  return response.ok || response.status === 404;
}

export async function setTournamentReadyCheckChoice(
  slug: string,
  choice: "yes" | "no",
  signal?: AbortSignal
): Promise<PlatformTournamentDeadlockReadyVote | null> {
  const maxAutomaticRetries = 2;
  for (let attempt = 0; attempt <= maxAutomaticRetries; attempt += 1) {
    try {
      return await platformApiRequest<PlatformTournamentDeadlockReadyVote>(
        `/tournaments/${slug}/deadlock/ready-check/vote`,
        {
          method: "POST",
          headers: {
            accept: "application/json",
            "content-type": "application/json"
          },
          body: JSON.stringify({ choice }),
          signal
        }
      );
    } catch (error) {
      const overload = error instanceof PlatformApiError
        && error.status === 503
        && error.code === "READY_VOTE_OVERLOADED"
        && error.retryable;
      if (!overload || attempt >= maxAutomaticRetries) {
        throw error;
      }
      const delayMs = readyVoteRetryDelayMs(error, attempt);
      await abortableDelay(delayMs, signal);
    }
  }
  return null;
}

function readyVoteRetryDelayMs(error: PlatformApiError, retryIndex: number): number {
  const lowerMs = retryIndex === 0 ? 150 : 400;
  const upperMs = retryIndex === 0 ? 350 : 800;
  const jitteredMs = lowerMs + Math.random() * (upperMs - lowerMs);
  const serverMs = error.retryAfterMs ?? (
    error.retryAfterSeconds === null ? 0 : error.retryAfterSeconds * 1000
  );
  return Math.min(2000, Math.max(jitteredMs, serverMs));
}

export async function getTournamentAutoAssignmentState(
  slug: string,
  requestHeaders: HeadersInit = {}
): Promise<PlatformTournamentDeadlockAutoAssignmentState | null> {
  const headers = new Headers(requestHeaders);
  headers.set("accept", "application/json");
  try {
    const response = await platformFetch(`${apiBaseUrl}/tournaments/${slug}/deadlock/auto-assignment`, {
      headers,
      credentials: "include",
      cache: "no-store"
    });
    if (!response.ok) {
      return null;
    }
    return await response.json() as PlatformTournamentDeadlockAutoAssignmentState;
  } catch {
    return null;
  }
}

export async function queueTournamentAutoAssignmentRun(
  slug: string
): Promise<PlatformTournamentDeadlockAutoAssignmentJob | null> {
  try {
    const response = await platformFetch(`${apiBaseUrl}/tournaments/${slug}/deadlock/auto-assignment/run-async`, {
      method: "POST",
      headers: { accept: "application/json" },
      credentials: "include",
      cache: "no-store"
    });
    if (!response.ok) {
      return null;
    }
    return await response.json() as PlatformTournamentDeadlockAutoAssignmentJob;
  } catch {
    return null;
  }
}

export async function getTournamentBracket(
  slug: string,
  requestHeaders: HeadersInit = {},
  options: {
    teamsView?: "summary" | "full";
    teamId?: string;
    inviteCode?: string;
    signal?: AbortSignal;
    ifNoneMatch?: string | null;
    cachedBracket?: Bracket | null;
    onResponse?: (response: Response) => void;
  } = {}
): Promise<Bracket | null> {
  const headers = new Headers(requestHeaders);
  headers.set("accept", "application/json");
  if (options.ifNoneMatch) {
    headers.set("if-none-match", options.ifNoneMatch);
  }
  try {
    const params = new URLSearchParams({
      teams_view: options.teamsView ?? "summary"
    });
    if (options.teamId) params.set("team_id", options.teamId);
    const inviteCode = normalizeTournamentInviteCode(options.inviteCode);
    if (inviteCode) {
      params.set("invite_code", inviteCode);
    }
    const response = await platformFetch(`${apiBaseUrl}/tournaments/${slug}/bracket?${params.toString()}`, {
      headers,
      credentials: "include",
      cache: "no-store",
      signal: options.signal
    });
    options.onResponse?.(response);
    if (response.status === 304) {
      return options.cachedBracket ?? null;
    }
    if (!response.ok) {
      return null;
    }
    return mapBracket(await response.json() as ApiBracket);
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }
    return null;
  }
}

export async function resetTournamentBracket(slug: string): Promise<Bracket | null> {
  const response = await platformFetch(`${apiBaseUrl}/tournaments/${slug}/bracket`, {
    method: "DELETE",
    headers: { accept: "application/json" },
    credentials: "include",
    cache: "no-store"
  });
  if (!response.ok) {
    return null;
  }
  return mapBracket(await response.json() as ApiBracket);
}

function mapTournamentSummary(item: ApiTournamentListItem): TournamentSummary {
  const status = mapStatus(item.status);
  const registrationClosesAt = item.registration_closes_at ?? item.ready_check_starts_at ?? item.captain_selection_starts_at ?? item.starts_at ?? null;

  return {
    id: item.id,
    slug: item.slug,
    title: item.name,
    organizerUserId: item.organizer_user_id,
    organizerName: item.organizer_display_name ?? "Организатор",
    organizerAvatarUrl: item.organizer_avatar_url ?? null,
    organizerAvatarMedia: item.organizer_avatar_media ?? null,
    coverUrl: item.cover_url ?? null,
    coverMedia: item.cover_media ?? null,
    startsAtIso: item.starts_at ?? null,
    registrationClosesAtIso: registrationClosesAt,
    ...tournamentDateLabels(item.starts_at, item.ends_on),
    registrationTimerLabel: registrationTimerLabel(status),
    startTimerLabel: formatStartTimerLabel(item.starts_at),
    status,
    visibility: normalizeVisibility(item.visibility),
    bracketType: "single_elimination",
    theme: "theme-teal",
    allowedRanks: normalizeAllowedRanks(item.allowed_ranks ?? []),
    participantCount: item.participant_count ?? 0,
    maxParticipants: item.max_participants ?? null,
    teamsCount: item.teams_count ?? 128,
    currentUserParticipantStatus: item.current_user_participant_status ?? null,
    currentUserTeamId: item.current_user_team_id,
    currentUserIsSubstitute: item.current_user_is_substitute,
    stateVersion: item.state_version ?? null
  };
}

function mapTournamentDetail(
  item: ApiTournamentDetail,
  registrations: Registration[],
  bracket: Bracket | null = null,
  workflow: {
    serverTime: string;
    registrationPreview?: TournamentDetail["registrationPreview"];
    readyCheckState?: PlatformTournamentDeadlockReadyCheckState | null;
    publishedTeamsCount?: number;
    deadlockAssignment?: PlatformTournamentDeadlockAutoAssignmentState["published_run"] | null;
    activeCommitment?: TournamentDetail["activeCommitment"];
  }
): TournamentDetail {
  const mappedBracket = bracket ?? emptyBracket(item.id, mapStatus(item.status));
  const teams = mappedBracket.teams;

  return {
    ...mapTournamentSummary(item),
    formedTeamsCount: teams.length || workflow.publishedTeamsCount || undefined,
    serverTime: workflow.serverTime,
    description: item.description ?? "",
    inviteCode: item.invite_code ?? null,
    visibility: normalizeVisibility(item.visibility),
    bracketType: "single_elimination",
    matchFormat: item.match_format ?? "bo1",
    semifinalFormat: item.semifinal_format ?? item.match_format ?? "bo1",
    finalFormat: item.final_format ?? "bo3",
    participantMode: item.format_slug,
    schedule: mapSchedule(item),
    registrations,
    registrationPreview: workflow.registrationPreview,
    teams,
    bracket: { ...mappedBracket, teams },
    readyCheckState: workflow.readyCheckState ?? null,
    deadlockAssignment: workflow.deadlockAssignment ?? null,
    activeCommitment: workflow.activeCommitment ?? null
  };
}

function mapPlayerProfile(
  item: ApiPlayerProfile,
  deadlockProfile: ApiDeadlockProfile | null = null,
  scope: "personal" | "public" | "tournament" = "personal"
): PlayerProfile {
  const id = item.id ?? item.user_id ?? deadlockProfile?.user_id ?? "";
  const displayName = item.display_name ?? item.handle ?? id;
  const handle = item.handle ?? displayName;
  const heroes = deadlockProfile?.pool ?? item.hero_pool ?? item.pool ?? [];
  const availableHeroNames = [...deadlockHeroes, ...heroes.filter((hero) => !deadlockHeroes.includes(hero as (typeof deadlockHeroes)[number]))];
  const rank = deadlockProfile?.rank ?? item.rank ?? "";
  const subrank = deadlockProfile?.subrank ?? item.subrank;
  const hoursRange = deadlockProfile?.playtime ?? item.hours_range ?? item.playtime ?? "";
  const roles = deadlockProfile?.roles ?? item.roles ?? [];
  const completionPercent = item.completion_percent ?? calculateProfileCompletion({
    handle,
    rank,
    subrank,
    hoursRange,
    roles,
    heroes
  });

  return {
    id,
    displayName,
    handle,
    avatarUrl: item.avatar_url ?? null,
    avatarMedia: item.avatar_media ?? null,
    bannerUrl: item.banner_url ?? null,
    bannerRemoved: item.banner_removed ?? false,
    bannerMedia: item.banner_media ?? null,
    accountEmail: scope === "personal" ? item.account_email ?? "" : "",
    rank,
    subrank: subrank == null ? "" : romanSubrank(Number(subrank)),
    hoursRange,
    roles,
    heroes,
    heroPool: availableHeroNames.map((hero) => ({ name: hero, theme: "h-blue" })),
    completionPercent,
    teamName: item.captain_team_name ?? "",
    teamAvatarMedia: item.team_avatar_media ?? null,
    showDiscord: item.show_discord ?? true,
    showTelegram: item.show_telegram ?? true,
    teammatePreferences: [],
    contacts: [
      ...(scope === "personal" ? [{ label: "Почта", value: item.contact_email ?? item.account_email ?? "" }] : []),
      { label: "Discord", value: item.discord_account ?? "" },
      { label: "Telegram", value: item.telegram_account ?? "" },
      ...(scope === "public" ? [] : [{ label: "Steam ID", value: item.steam_id ?? "" }]),
      { label: "Регион", value: item.region ?? "" }
    ]
  };
}

function mapStatsOverview(item: ApiStatsOverview): PlatformStatsOverview {
  return {
    total_tournaments: numericStat(item.total_tournaments),
    completed_tournaments: numericStat(item.completed_tournaments),
    active_upcoming_tournaments: numericStat(item.active_upcoming_tournaments),
    registered_participants: numericStat(item.registered_participants),
    completed_matches: numericStat(item.completed_matches),
    deadlock_profiles_total: numericStat(item.deadlock_profiles_total),
    registered_participants_with_deadlock_profile: numericStat(item.registered_participants_with_deadlock_profile),
    deadlock_profile_coverage_percent: numericStat(item.deadlock_profile_coverage_percent),
    deadlock_rank_distribution: normalizeRankDistribution(item.deadlock_rank_distribution)
  };
}

function numericStat(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? Math.max(0, Math.round(value)) : 0;
}

function normalizeRankDistribution(rawValue: unknown): PlatformStatsRankBucket[] {
  if (Array.isArray(rawValue)) {
    return rawValue
      .map((item) => {
        if (!item || typeof item !== "object") {
          return null;
        }
        const bucket = item as { rank?: unknown; rank_code?: unknown; count?: unknown; total?: unknown };
        const rank = typeof bucket.rank === "string"
          ? bucket.rank
          : typeof bucket.rank_code === "string"
            ? bucket.rank_code
            : "";
        const count = numericStat(bucket.count ?? bucket.total);
        return rank ? { rank, count } : null;
      })
      .filter((item): item is PlatformStatsRankBucket => item !== null);
  }

  if (rawValue && typeof rawValue === "object") {
    return Object.entries(rawValue as Record<string, unknown>).map(([rank, count]) => ({
      rank,
      count: numericStat(count)
    }));
  }

  return [];
}

function mapDeadlockProfileUpdatePayload(payload: PlayerProfileUpdatePayload): ApiDeadlockProfileUpdate {
  return {
    rank: payload.rank ?? "",
    subrank: numericSubrank(payload.subrank),
    playtime: payload.hours_range ?? "",
    roles: payload.roles ?? [],
    pool: payload.hero_pool ?? [],
    captain_priority: normalizeCaptainPriority(payload.captain_preference)
  };
}

function numericSubrank(subrank: string | null | undefined): number {
  const value = (subrank ?? "").trim();
  const roman: Record<string, number> = {
    I: 1,
    II: 2,
    III: 3,
    IV: 4,
    V: 5,
    VI: 6
  };
  return roman[value] ?? (Number(value) || 1);
}

function romanSubrank(subrank: number): string {
  return ["", "I", "II", "III", "IV", "V", "VI"][subrank] ?? String(subrank);
}

function normalizeCaptainPriority(value: Record<string, unknown> | undefined): string {
  const raw = String(value?.captain_probability ?? "Нейтрально");
  if (raw === "Повысить") {
    return "yes";
  }
  if (raw === "Понизить") {
    return "no";
  }
  return "neutral";
}

function calculateProfileCompletion(profile: {
  handle: string;
  rank: string;
  subrank: string | number | null | undefined;
  hoursRange: string;
  roles: string[];
  heroes: string[];
}): number {
  const checks = [
    Boolean(profile.handle),
    Boolean(profile.rank),
    Boolean(profile.subrank),
    Boolean(profile.hoursRange),
    profile.roles.length > 0,
    profile.heroes.length > 0
  ];
  return Math.round((checks.filter(Boolean).length / checks.length) * 100);
}

function mapSchedule(item: ApiTournamentDetail): TournamentSchedule | null {
  const registrationStartsAt = item.registration_starts_at ?? "";
  const registrationClosesAt = item.registration_closes_at ?? item.ready_check_starts_at ?? "";
  const checkInStartsAt = item.ready_check_starts_at ?? "";
  const checkInEndsAt = item.ready_check_ends_at ?? item.captain_selection_starts_at ?? "";
  const teamsFormAt = item.captain_selection_starts_at ?? "";
  const startsAt = item.starts_at ?? "";

  if (!registrationStartsAt && !registrationClosesAt && !checkInStartsAt && !checkInEndsAt && !teamsFormAt && !startsAt) {
    return null;
  }

  return {
    registrationStartsAt,
    registrationClosesAt,
    checkInStartsAt,
    checkInEndsAt,
    teamsFormAt,
    startsAt,
    timezone: "Europe/Moscow"
  };
}

function mapRegistration(item: ApiRegistration): Registration {
  return {
    id: item.id,
    userId: item.user_id,
    displayName: item.display_name,
    entryType: item.entry_type,
    teamName: item.team_name ?? null,
    status: item.status,
    checkInStatus: item.status === "checked_in" ? "checked_in" : "pending",
    registeredAt: item.created_at,
    checkedInAt: null
  };
}

function dedupeRegistrations(registrations: Registration[]): Registration[] {
  const seen = new Set<string>();
  return registrations.filter((registration) => {
    if (seen.has(registration.id)) {
      return false;
    }
    seen.add(registration.id);
    return true;
  });
}

function mapTeam(item: ApiTeam): Team {
  return {
    id: item.id,
    name: item.name ?? "Команда",
    seed: item.seed ?? null,
    starterStrength: item.starter_strength ?? null,
    starterAverageStrength: item.starter_average_strength ?? null,
    captainId: item.captain_id ?? null,
    color: item.color ?? null,
    emblem: item.emblem ?? null,
    members: (item.members ?? []).map(mapTeamMember)
  };
}

function mapTeamMember(item: ApiTeamMember): TeamMember {
  return {
    userId: item.user_id,
    roles: item.roles ?? undefined,
    heroes: item.heroes ?? undefined,
    handle: item.handle ?? item.display_name ?? "Игрок",
    avatarUrl: item.avatar_url ?? null,
    rank: item.rank ?? null,
    subrank: item.subrank == null ? "" : romanSubrank(item.subrank),
    isCaptain: Boolean(item.is_captain),
    isSubstitute: Boolean(item.is_substitute)
  };
}

function mapMatch(item: ApiMatch): Match {
  const teamAId = item.team_a_id ?? teamIdFromMatchLabel(item.home_label);
  const teamBId = item.team_b_id ?? teamIdFromMatchLabel(item.away_label);
  const winnerTeamId = item.winner_team_id
    ?? (item.winner_side === "home" ? teamAId : item.winner_side === "away" ? teamBId : null);
  return {
    id: item.id,
    roundNumber: item.round_number ?? 1,
    matchOrder: item.match_order ?? item.sequence_number ?? 1,
    teamAId,
    teamBId,
    homeLabel: item.home_label ?? "TBD",
    awayLabel: item.away_label ?? "TBD",
    scoreA: item.score_a ?? item.home_score ?? null,
    scoreB: item.score_b ?? item.away_score ?? null,
    winnerTeamId,
    homeSourceMatchId: item.home_source_match_id ?? null,
    awaySourceMatchId: item.away_source_match_id ?? null,
    status: item.status ?? "scheduled",
    matchFormat: item.match_format ?? "bo1",
    ready: Boolean(item.ready ?? (teamAId && teamBId)),
    scheduledAt: item.scheduled_at ?? null,
    roundScheduledAt: item.round_scheduled_at ?? null,
    scheduleOverride: item.schedule_override ?? Boolean(item.scheduled_at)
  };
}

function teamIdFromMatchLabel(label: string | null | undefined): string | null {
  const normalized = (label ?? "").trim();
  if (!normalized.startsWith("Team ")) {
    return null;
  }
  const teamId = normalized.slice("Team ".length).trim();
  return teamId || null;
}

export function winsRequired(format: string): number {
  return format === "bo5" ? 3 : format === "bo3" ? 2 : format === "bo1" ? 1 : 0;
}

// A legacy server ignores return_bracket and sends only the changed match.
// Only consume the complete manager projection for this exact transition.
export function updatedBracket(value: unknown, current: Bracket, score?: {
  matchId: string;
  home: number;
  away: number;
}): Bracket | null {
  const item = value as ApiBracket | null;
  if (!item || item.tournament_id !== current.tournamentId
    || item.revision !== current.revision + 1 || item.status !== "ready"
    || (item.tournament_status !== "completed" && item.tournament_status !== current.tournamentStatus)
    || item.can_manage !== true || typeof item.capabilities?.can_manage !== "boolean"
    || typeof item.capabilities.can_schedule_matches !== "boolean"
    || typeof item.capabilities.can_report_matches !== "boolean"
    || !Array.isArray(item.teams) || item.teams.length !== current.teams.length
    || !Array.isArray(item.matches) || item.matches.length !== current.matches.length) {
    return null;
  }
  const teamIds = new Set(current.teams.map((team) => team.id));
  const remainingTeams = new Set(teamIds);
  const remainingMatches = new Set(current.matches.map((match) => match.id));
  if (!item.teams.every((team) => team && remainingTeams.delete(team.id)
    && typeof team.name === "string" && Array.isArray(team.members) && !team.members.length
    && (team.starter_strength == null || Number.isFinite(team.starter_strength)))
    || !item.matches.every((match) => match && remainingMatches.delete(match.id)
      && Number.isInteger(match.round_number) && Number.isInteger(match.match_order)
      && typeof match.status === "string" && typeof match.match_format === "string"
      && (match.team_a_id === null || teamIds.has(match.team_a_id ?? ""))
      && (match.team_b_id === null || teamIds.has(match.team_b_id ?? ""))
      && typeof match.home_label === "string" && typeof match.away_label === "string"
      && match.score_a === match.home_score && match.score_b === match.away_score
      && (match.score_a === null || Number.isInteger(match.score_a))
      && (match.score_b === null || Number.isInteger(match.score_b))
      && (match.scheduled_at === null || (typeof match.scheduled_at === "string"
        && Number.isFinite(Date.parse(match.scheduled_at))))
      && (match.round_scheduled_at == null || (typeof match.round_scheduled_at === "string"
        && Number.isFinite(Date.parse(match.round_scheduled_at))))
      && (match.schedule_override === undefined || typeof match.schedule_override === "boolean")
      && typeof match.ready === "boolean")) {
    return null;
  }
  if (score) {
    const scored = item.matches.find((match) => match.id === score.matchId);
    if (!scored) return null;
    const reset = !score.home && !score.away;
    const wins = winsRequired(scored.match_format ?? "");
    const complete = Math.max(score.home, score.away) === wins;
    const winner = score.home > score.away ? scored.team_a_id : scored.team_b_id;
    if (!wins || !scored.team_a_id || !scored.team_b_id
      || scored.status !== (reset ? "scheduled" : complete ? "completed" : "live")
      || scored.score_a !== (reset ? null : score.home)
      || scored.score_b !== (reset ? null : score.away)
      || scored.winner_team_id !== (complete ? winner : null)) {
      return null;
    }
  }
  return mapBracket(item);
}

function mapBracket(item: ApiBracket): Bracket {
  const tournamentStatus = mapStatus(item.tournament_status);
  const canManage = Boolean(item.capabilities?.can_manage ?? item.can_manage);
  const terminal = tournamentStatus === "completed" || tournamentStatus === "cancelled";
  const canScheduleMatches = Boolean(
    item.capabilities?.can_schedule_matches
      ?? (canManage && !terminal),
  );
  const canReportMatches = Boolean(
    item.capabilities?.can_report_matches
      ?? (canManage && !terminal && (
        tournamentStatus === "registration_closed" || tournamentStatus === "in_progress"
      )),
  );
  return {
    tournamentId: item.tournament_id ?? "",
    status: mapBracketStatus(item.status),
    tournamentStatus,
    revision: item.revision ?? 0,
    capabilities: {
      canManage,
      canScheduleMatches,
      canReportMatches,
    },
    canManage,
    teams: (item.teams ?? []).map(mapTeam),
    matches: (item.matches ?? []).map(mapMatch),
  };
}

function emptyBracket(tournamentId: string, tournamentStatus: TournamentStatus): Bracket {
  return {
    tournamentId,
    status: "pending",
    tournamentStatus,
    revision: 0,
    capabilities: {
      canManage: false,
      canScheduleMatches: false,
      canReportMatches: false,
    },
    canManage: false,
    teams: [],
    matches: [],
  };
}

function mapBracketStatus(status: string | null | undefined): Bracket["status"] {
  switch (status) {
    case "teams_ready":
    case "ready":
    case "pending":
      return status;
    default:
      return "pending";
  }
}

function mapStatus(status: string | null | undefined): TournamentStatus {
  switch (status) {
    case "registration_open":
    case "registration_closed":
    case "in_progress":
    case "completed":
    case "cancelled":
      return status;
    default:
      return "registration_closed";
  }
}

function formatStartTimerLabel(value: string | null | undefined): string {
  if (!value) {
    return "Дата старта уточняется";
  }

  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) {
    return "Дата старта уточняется";
  }

  return "Старт через";
}

function normalizeAllowedRanks(values: string[]): string[] {
  const normalized = values.map(normalizeRankCode).filter(Boolean);
  return normalized.length > 0
    ? sortRanksByStrengthDesc([...new Set(normalized)])
    : ranks.map((rank) => rank.code);
}

function normalizeRankCode(value: string): string {
  return ranks.find((rank) => rank.code === value || rank.label === value)?.code ?? "";
}

function mapCreatePayload(payload: TournamentCreatePayload) {
  const teamsFormAt = payload.schedule.teams_form_at || null;

  return {
    name: payload.title.trim(),
    description: payload.description.trim() || null,
    cover_url: payload.cover_url?.trim() || null,
    visibility: payload.visibility === "private" ? "invite_only" : "public",
    invite_code: payload.invite_code?.trim() || null,
    format_slug: "solo",
    allowed_ranks: sortRanksByStrengthDesc(payload.allowed_rank_codes).map(rankCodeToApiName),
    max_participants: payload.max_participants ?? null,
    registration_starts_at: payload.schedule.registration_starts_at || null,
    registration_closes_at: payload.schedule.registration_closes_at || null,
    ready_check_starts_at: payload.schedule.check_in_starts_at || payload.schedule.registration_closes_at || null,
    ready_check_ends_at: teamsFormAt,
    captain_selection_starts_at: teamsFormAt,
    starts_at: payload.starts_at || null,
    ends_on: payload.ends_on,
    match_format: payload.match_format || "bo1",
    semifinal_format: payload.semifinal_format,
    final_format: payload.final_format || "bo3",
    captain_response_deadline_minutes: 10,
    teams_count: payload.teams_count
  };
}

function rankCodeToApiName(value: string): string {
  return ranks.find((rank) => rank.code === value)?.label ?? value;
}
