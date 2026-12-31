import { expect, test } from "@playwright/test";
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import LiveCountReporter from "../support/live-count-reporter.cjs";
import {
  LIVE_USER_BROWSER_GATE_ATTACHMENT_NAME,
  LIVE_USER_PAGE_ACTION_TIMEOUT_MS,
  createLiveUserBrowserGateCapture,
  installLiveUserBrowserGate,
  liveUserBrowserGateAttachment,
  navigatePageAfterPendingPostFetches,
} from "../support/live-user-browser-gate";
import { validateLiveQaOrigin } from "../support/live-qa-origin";
import { assertLiveQaChromiumSandbox } from "../support/live-qa-sandbox";

const enabled = process.env.PLATFORM_LIVE_USER_QA === "1";
const qaRunnerUid = enabled ? requireQaRunnerUid() : null;
const marker = process.env.PLATFORM_LIVE_USER_QA_MARKER ?? `liveqa-${Date.now()}`;
const origin = enabled
  ? validateLiveQaOrigin({
    allowLoopback: process.env.PLATFORM_LIVE_CSP_ALLOW_LOOPBACK === "1",
    configured: process.env.PLAYWRIGHT_LIVE_BASE_URL,
    expected: process.env.PLATFORM_LIVE_EXPECTED_ORIGIN,
  })
  : (process.env.PLAYWRIGHT_LIVE_BASE_URL ?? "http://127.0.0.1").replace(/\/$/, "");
const csrfTokens = new WeakMap<import("@playwright/test").BrowserContext, string>();
type UserApiOperation = keyof typeof LiveCountReporter.USER_API_OPERATION_CONTRACTS;
type UserApiFailureKind = "unexpected_status" | "invalid_json" | "request_error";
type UserApiFailureCandidate = {
  kind: UserApiFailureKind;
  operation: UserApiOperation;
  method: "GET" | "POST" | "PATCH";
  expected_status: number;
  actual_status: number | null;
  source_file: string | null;
  source_line: number | null;
  source_column: number | null;
};
let latestApiFailure: UserApiFailureCandidate | null = null;

test.skip(!enabled, "PLATFORM_LIVE_USER_QA=1 is required.");
test.setTimeout(600_000);
test.beforeEach(() => {
  latestApiFailure = null;
});
test.afterEach(async ({}, testInfo) => {
  const candidate = latestApiFailure;
  latestApiFailure = null;
  const sourceFile = candidate?.source_file;
  const sourceLine = candidate?.source_line;
  const sourceColumn = candidate?.source_column;
  if (
    !candidate
    || testInfo.status === testInfo.expectedStatus
    || sourceFile !== "tests/smoke/live-user-journey.spec.ts"
    || sourceLine === null
    || sourceLine === undefined
    || sourceColumn === null
    || sourceColumn === undefined
  ) return;
  const attachment = LiveCountReporter.createLiveUserApiFailureAttachment({
    ...candidate,
    source_file: sourceFile,
    source_line: sourceLine,
    source_column: sourceColumn,
  });
  if (!attachment) return;
  try {
    await testInfo.attach(attachment.name, {
      body: attachment.body,
      contentType: attachment.contentType,
    });
  } catch {
    // A failed optional attachment must not replace the original QA failure.
  }
});

test("live player completes the accelerated tournament journey through visible controls", async ({ browser }, testInfo) => {
  const sessions = loadQaSessions();
  const inventory = loadInventory(sessions);
  const helperContexts: import("@playwright/test").BrowserContext[] = [];
  const authenticatedRosterContexts: import("@playwright/test").BrowserContext[] = [];
  const organizerContext = await browser.newContext();
  const playerContext = await browser.newContext();
  organizerContext.setDefaultTimeout(LIVE_USER_PAGE_ACTION_TIMEOUT_MS);
  playerContext.setDefaultTimeout(LIVE_USER_PAGE_ACTION_TIMEOUT_MS);
  const browserGateCapture = createLiveUserBrowserGateCapture();
  const browserGateFailures = browserGateCapture.failures;
  const confirmedBrowserMutations = new Set<string>();
  await Promise.all([
    installLiveUserBrowserGate(
      organizerContext,
      "organizer",
      origin,
      browserGateCapture,
      confirmedBrowserMutations,
      "organizer",
    ),
    installLiveUserBrowserGate(
      playerContext,
      "player",
      origin,
      browserGateCapture,
      confirmedBrowserMutations,
      "player",
    ),
  ]);
  await assertLiveQaChromiumSandbox(organizerContext, browser.browserType().name());
  const tournamentName = `QA ${marker.slice(-20)}`;
  let tournamentSlug = "";

  try {
    authenticatedRosterContexts.push(organizerContext);
    await authenticateQaContext(
      organizerContext,
      sessions.cookieName,
      sessions.rosterSessions[0],
      sessions.expiresAt,
    );
    const helpers: import("@playwright/test").BrowserContext[] = [];
    for (let index = 0; index < 12; index += 1) {
      const context = await browser.newContext();
      helperContexts.push(context);
      helpers.push(context);
      await installLiveUserBrowserGate(
        context,
        `roster-${index + 1}`,
        origin,
        browserGateCapture,
        confirmedBrowserMutations,
        "roster",
      );
      authenticatedRosterContexts.push(context);
      await authenticateQaContext(
        context,
        sessions.cookieName,
        sessions.rosterSessions[index + 1],
        sessions.expiresAt,
      );
    }
    await authenticateQaContext(
      playerContext,
      sessions.cookieName,
      sessions.workflowPlayer,
      sessions.expiresAt,
    );

    const coverPage = await organizerContext.newPage();
    await coverPage.goto(`${origin}/tournaments/new`);
    const coverPreview = coverPage.locator(".cover-box .cover-preview-image");
    // A template change proves the form handles input before selecting a file.
    await coverPage.getByRole("button", { name: "Шаблон 2", exact: true }).click();
    await expect(coverPreview).toHaveAttribute("src", /tournament-cover-template-2-v1\.webp/u);
    await coverPage.getByLabel("Загрузить обложку турнира").setInputFiles({
      name: `${marker}-cover.png`,
      mimeType: "image/png",
      buffer: Buffer.from(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lq2ZAAAAAElFTkSuQmCC",
        "base64",
      ),
    });
    await expect(coverPreview).toHaveAttribute("src", /^blob:/u);
    await expect(coverPreview).toHaveCSS("object-fit", "cover");
    await coverPage.close();

    let playerPage: import("@playwright/test").Page = await playerContext.newPage();
    browserGateCapture.checkpoint = "profile";
    await playerPage.goto(`${origin}/profile/me`);
    await expect(playerPage).toHaveURL(/\/profile\/me$/);
    await screenshot(playerPage, testInfo, "01-workflow-player-ready");

    await playerPage.getByTestId("profile-pill-phantom").click();
    await playerPage.getByTestId("profile-pill-vi").click();
    await playerPage.getByTestId("profile-hours").click();
    await playerPage.getByTestId("profile-pill-1501-2000").click();
    await playerPage.getByTestId("profile-pill-carry").click();
    await playerPage.getByRole("tab", { name: "Мои герои" }).click();
    await playerPage.getByRole("button", { name: "Abrams", exact: true }).click();
    await playerPage.getByRole("button", { name: "Apollo", exact: true }).click();
    const profileUpdateResponse = playerPage.waitForResponse((response) => (
      response.request().method() === "PUT"
      && new URL(response.url()).pathname === "/api/v1/profiles/me/deadlock"
    ));
    await playerPage.getByRole("button", { name: "Bebop", exact: true }).click();
    expect((await profileUpdateResponse).status()).toBe(200);
    await expect(playerPage.getByTestId("profile-save-status")).toHaveText(/Сохранено/);
    confirmedBrowserMutations.add("PUT:/api/v1/profiles/me/deadlock");
    await screenshot(playerPage, testInfo, "02-profile-complete");

    const created = await apiJson<{ id: string; slug: string }>(
      organizerContext,
      "tournament_create",
      "/tournaments",
      {
        name: tournamentName,
        description: `Accelerated live browser acceptance ${marker}.`,
        visibility: "invite_only",
        format_slug: "solo",
        allowed_ranks: ["Eternus", "Ascendant", "Phantom", "Oracle", "Emissary", "Ritualist"],
        max_participants: 14,
        match_format: "bo1",
        final_format: "bo1",
        teams_count: 2
      },
    );
    recordInventoryId(inventory, "tournament_ids", created.id);
    tournamentSlug = created.slug;
    await apiJson(organizerContext, "tournament_status", `/tournaments/${tournamentSlug}/status`, { status: "registration_open" });
    const invite = await apiJson<{ code: string }>(
      organizerContext,
      "invite_create",
      `/tournaments/${tournamentSlug}/invites`,
      { note: marker, max_uses: 20, expires_at: null },
    );

    await apiJson(organizerContext, "tournament_join", `/tournaments/${tournamentSlug}/join`, { entry_type: "solo" });
    for (const context of helpers) {
      await apiJson(context, "invite_claim", "/tournaments/invites/claim", { code: invite.code, entry_type: "solo", team_name: null });
      await apiJson(
        context,
        "tournament_join",
        `/tournaments/${tournamentSlug}/join`,
        { entry_type: "solo", invite_code: invite.code },
      );
    }

    browserGateCapture.checkpoint = "registration";
    const tournamentsLink = playerPage.locator('.site-header nav a[href="/tournaments"]');
    await expect(tournamentsLink).toBeVisible();
    await tournamentsLink.click();
    await expect(playerPage).toHaveURL(`${origin}/tournaments`);
    await playerPage.getByLabel("Код приглашения").fill(invite.code);
    const normalizedInviteCode = invite.code.trim().toUpperCase();
    const tournamentDetailUrl = (
      `${origin}/tournaments/${encodeURIComponent(tournamentSlug)}`
      + `?invite_code=${encodeURIComponent(normalizedInviteCode)}`
    );
    await expect(playerPage).toHaveURL(
      tournamentDetailUrl,
    );
    await playerPage.getByRole("button", { name: "Зарегистрироваться" }).click();
    await playerPage.getByRole("button", { name: "Подтвердить регистрацию" }).click();
    await playerPage.getByTestId("stage-0").click();
    await expect(playerPage.getByRole("button", { name: "Отменить регистрацию" })).toBeVisible();
    await expect(playerPage.getByRole("heading", { name: "Вы зарегистрированы" })).toBeVisible();
    await screenshot(playerPage, testInfo, "03-registered");

    browserGateCapture.checkpoint = "ready_check";
    await apiJson(organizerContext, "tournament_status", `/tournaments/${tournamentSlug}/status`, { status: "registration_closed" });
    await apiJson(organizerContext, "ready_check_start", `/tournaments/${tournamentSlug}/deadlock/ready-check/start`, undefined);
    const readyCheckPage = await playerContext.newPage();
    await navigatePageAfterPendingPostFetches(
      readyCheckPage,
      (timeout) => readyCheckPage.goto(tournamentDetailUrl, { timeout }),
    );
    // Keep the registration page alive under the same context gate while the
    // new authenticated page reads the server-updated Ready Check state.
    playerPage = readyCheckPage;
    await playerPage.getByRole("button", { name: "Подтвердить участие" }).click();
    await expect(playerPage.getByRole("button", { name: "Отменить подтверждение" })).toBeVisible();
    await screenshot(playerPage, testInfo, "04-ready-confirmed");

    await apiJson(organizerContext, "ready_check_vote", `/tournaments/${tournamentSlug}/deadlock/ready-check/vote`, { choice: "yes" });
    for (const context of helpers) {
      await apiJson(context, "ready_check_vote", `/tournaments/${tournamentSlug}/deadlock/ready-check/vote`, { choice: "yes" });
    }
    await apiJson(organizerContext, "ready_check_close", `/tournaments/${tournamentSlug}/deadlock/ready-check/close`, undefined);
    await apiJson(organizerContext, "captain_round_start", `/tournaments/${tournamentSlug}/deadlock/captain-round/start`, { teams_count: 2 });

    // Assignment, publish, and lock are intentionally exercised through the
    // API control-plane in this MVP. This journey covers the player bracket
    // and report surfaces; it makes no promise of an organizer console for
    // those lifecycle controls.
    browserGateCapture.checkpoint = "assignment";
    await apiJson(organizerContext, "assignment_start", `/tournaments/${tournamentSlug}/deadlock/auto-assignment/run-async`, undefined);
    const run = await pollAssignment(organizerContext, tournamentSlug);
    await apiJson(organizerContext, "assignment_publish", `/tournaments/${tournamentSlug}/deadlock/auto-assignment/${run.id}/publish`, undefined);
    await apiJson(organizerContext, "assignment_lock", `/tournaments/${tournamentSlug}/deadlock/auto-assignment/${run.id}/lock`, undefined);
    const bracketAfterLock = await apiJson<{
      revision: number;
      matches: Array<{ id: string; round_number: number }>;
    }>(
      organizerContext,
      "bracket_read",
      `/tournaments/${tournamentSlug}/bracket?teams_view=summary`,
      undefined,
    );
    expect(bracketAfterLock.revision).toBe(1);
    expect(bracketAfterLock.matches.length).toBeGreaterThan(0);
    expect(bracketAfterLock.matches.some((match) => match.round_number === 1)).toBe(true);

    browserGateCapture.checkpoint = "bracket";
    await Promise.all([
      organizerContext.addInitScript(() => { Math.random = () => 0; }),
      playerContext.addInitScript(() => { Math.random = () => 0; }),
    ]);
    const bracketReadPage = await playerContext.newPage();
    await navigatePageAfterPendingPostFetches(
      bracketReadPage,
      (timeout) => bracketReadPage.goto(tournamentDetailUrl, { timeout }),
    );
    // Keep the Ready Check page alive under the same context gate while this
    // page reads the server-updated bracket state.
    playerPage = bracketReadPage;
    await expect(playerPage.getByRole("button", { name: "Состав команды" })).toBeVisible();
    const bracketPath = `/tournaments/${encodeURIComponent(tournamentSlug)}/bracket`;
    const bracketRoute = `${origin}${bracketPath}`;
    // The active player has membership; the workspace intentionally omits the
    // supplied bearer code and exposes the member-only path without a query.
    const playerBracketHref = bracketPath;
    const openBracketLink = playerPage.locator(`a[href="${playerBracketHref}"]`);
    await expect(openBracketLink).toBeVisible();
    await expect(openBracketLink).toHaveAttribute("href", playerBracketHref);
    await expect(openBracketLink).not.toHaveAttribute("aria-disabled", "true");
    let organizerPage: import("@playwright/test").Page = await organizerContext.newPage();
    // Install before bracket navigation so every timer on this page belongs to
    // the deterministic clock used by the no-background-refresh assertion.
    await playerPage.clock.install();
    await Promise.all([
      navigatePageAfterPendingPostFetches(
        organizerPage,
        (timeout) => organizerPage.goto(bracketRoute, { timeout }),
      ),
      navigatePageAfterPendingPostFetches(
        playerPage,
        (timeout) => openBracketLink.click({ timeout }),
      ),
    ]);
    await expect(playerPage).toHaveURL(`${origin}${playerBracketHref}`);
    await expect(playerPage.getByTestId("bracket-shell")).toBeVisible();
    await expect(organizerPage.getByTestId("bracket-shell")).toBeVisible();
    await assertManualBracketRefresh(
      organizerContext,
      playerPage,
      tournamentSlug,
    );
    await screenshot(playerPage, testInfo, "05-player-bracket");

    // The player-page reload above intentionally checks manual refresh
    // behavior. Read the organizer's new revision in another page of the same
    // authenticated context so the original bracket page stays active.
    const refreshedOrganizerPage = await organizerContext.newPage();
    await navigatePageAfterPendingPostFetches(
      refreshedOrganizerPage,
      (timeout) => refreshedOrganizerPage.goto(bracketRoute, { timeout }),
    );
    organizerPage = refreshedOrganizerPage;
    await expect(organizerPage.getByTestId("bracket-shell")).toBeVisible();

    const bracketBeforeScore = await apiJson<{
      matches: Array<{
        id: string;
        round_number: number;
        match_order: number;
        status: string;
        score_a?: number | null;
        score_b?: number | null;
        home_score?: number | null;
        away_score?: number | null;
      }>;
    }>(organizerContext, "bracket_read", `/tournaments/${tournamentSlug}/bracket?teams_view=summary`, undefined);
    await organizerPage.getByTestId("bracket-score-mode").click();
    await organizerPage.getByRole("button", { name: "Изменить счёт · Матч #1" }).click();
    const editableMatch = organizerPage.getByTestId("bracket-match")
      .filter({ has: organizerPage.getByRole("button", { name: "ОК" }) })
      .first();
    const matchIndex = await editableMatch.getAttribute("data-bracket-match-index");
    expect(matchIndex).toMatch(/^\d+$/u);
    // This journey creates exactly two teams and one BO1 match, so its layout
    // index must identify the sole persisted match across the terminal refresh.
    expect(bracketBeforeScore.matches).toHaveLength(1);
    expect(matchIndex).toBe("0");
    const layoutMatches = [...bracketBeforeScore.matches].sort((left, right) => (
      left.round_number - right.round_number || left.match_order - right.match_order
    ));
    const targetMatch = layoutMatches[Number(matchIndex)];
    expect(targetMatch).toBeDefined();
    const stableMatch = organizerPage.locator(
      `[data-testid="bracket-match"][data-bracket-match-index="${matchIndex}"]`,
    );
    await expect(stableMatch).toHaveCount(1);
    browserGateCapture.checkpoint = "score";
    await editableMatch.getByLabel("Счет хозяев").fill("1");
    await editableMatch.getByLabel("Счет гостей").fill("0");
    const scoreResponse = organizerPage.waitForResponse((response) => (
      response.request().method() === "POST"
      && new URL(response.url()).pathname.startsWith(
        `/api/v1/tournaments/${tournamentSlug}/matches/`,
      )
      && new URL(response.url()).pathname.endsWith("/report")
    ));
    await editableMatch.getByRole("button", { name: "ОК" }).click();
    expect((await scoreResponse).status()).toBe(200);
    await expect.poll(async () => {
      const [tournament, bracket] = await Promise.all([
        apiJson<{ status: string }>(organizerContext, "tournament_read", `/tournaments/${tournamentSlug}`, undefined),
        apiJson<{
          matches: Array<{
            id: string;
            status: string;
            score_a?: number | null;
            score_b?: number | null;
            home_score?: number | null;
            away_score?: number | null;
          }>;
        }>(organizerContext, "bracket_read", `/tournaments/${tournamentSlug}/bracket?teams_view=summary`, undefined),
      ]);
      const persistedMatch = bracket.matches.find((item) => item.id === targetMatch!.id);
      return {
        tournament_status: tournament.status,
        match_status: persistedMatch?.status ?? null,
        home_score: persistedMatch?.score_a ?? persistedMatch?.home_score ?? null,
        away_score: persistedMatch?.score_b ?? persistedMatch?.away_score ?? null,
      };
    }, { timeout: 10_000 }).toEqual({
      tournament_status: "completed",
      match_status: "completed",
      home_score: 1,
      away_score: 0,
    });
    await expect(stableMatch).toHaveCount(1);
    await expect(stableMatch.locator(".score-value")).toHaveText(["1", "0"]);
    await expect(stableMatch.locator(".match-controls")).toHaveCount(0);
    await expect(organizerPage.getByTestId("bracket-score-mode")).toHaveCount(0);
    await expect(organizerPage.getByTestId("bracket-schedule-mode")).toHaveCount(0);
    await expect(stableMatch.locator(".match-schedule-controls")).toHaveCount(0);
    await screenshot(organizerPage, testInfo, "06-final-score");
  } finally {
    browserGateCapture.phase = "logout";
    browserGateCapture.checkpoint = "logout";
    const logoutResults = await Promise.allSettled(
      [
        ...authenticatedRosterContexts.map((context) => (
          logoutQaAccount(context, { allowUnauthenticated: true })
        )),
        logoutQaAccount(playerContext, { allowUnauthenticated: true }),
      ],
    );
    const browserGateSnapshot = [...browserGateFailures];
    const browserGateAttachmentBody = JSON.stringify(
      liveUserBrowserGateAttachment(browserGateCapture),
    );
    await Promise.allSettled(helperContexts.map((context) => context.close()));
    await organizerContext.close();
    await playerContext.close();
    await testInfo.attach(LIVE_USER_BROWSER_GATE_ATTACHMENT_NAME, {
      body: browserGateAttachmentBody,
      contentType: "application/json",
    });
    const logoutFailures = logoutResults.filter((result) => result.status === "rejected");
    expect(
      logoutFailures,
      "every persistent roster and disposable player QA session must be invalidated",
    ).toHaveLength(0);
    expect(browserGateSnapshot, "live-user CSP/page/request browser failures").toEqual([]);
  }
});

type QaBrowserSession = {
  userId: string;
  sessionId: string;
  token: string;
};

type QaSessions = {
  marker: string;
  cookieName: string;
  expiresAt: number;
  rosterSessions: QaBrowserSession[];
  workflowPlayer: QaBrowserSession;
};

type QaInventory = {
  version: 1;
  marker: string;
  user_ids: string[];
  tournament_ids: string[];
  media_ids: string[];
};

function loadQaSessions(): QaSessions {
  const configuredPath = process.env.PLATFORM_LIVE_USER_QA_SESSIONS;
  if (!configuredPath || !path.isAbsolute(configuredPath)) {
    throw new Error("PLATFORM_LIVE_USER_QA_SESSIONS must be an absolute path.");
  }
  assertQaRunnerStateParent(configuredPath);
  const metadata = fs.lstatSync(configuredPath);
  if (metadata.isSymbolicLink() || !metadata.isFile()) {
    throw new Error("The live-user session fixture must be a regular file.");
  }
  if (metadata.uid !== qaRunnerUid || (metadata.mode & 0o777) !== 0o600 || metadata.size > 64 * 1024) {
    throw new Error("The live-user session fixture must be runner-owned 0600 and bounded.");
  }
  const raw = fs.readFileSync(configuredPath, "utf8");
  const payload = JSON.parse(raw) as Record<string, unknown>;
  if (
    !hasExactKeys(payload, [
      "version",
      "marker",
      "cookie_name",
      "created_at",
      "expires_at",
      "roster_sessions",
      "workflow_player",
    ])
    || payload.version !== 1
    || payload.marker !== marker
    || typeof payload.cookie_name !== "string"
    || !/^__Host-[A-Za-z0-9_-]{1,96}$/u.test(payload.cookie_name)
    || typeof payload.created_at !== "string"
    || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/u.test(payload.created_at)
    || typeof payload.expires_at !== "string"
    || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/u.test(payload.expires_at)
    || !Array.isArray(payload.roster_sessions)
    || payload.roster_sessions.length !== 13
  ) {
    throw new Error("The live-user session fixture has an unexpected schema.");
  }
  const createdAt = Date.parse(payload.created_at);
  const expiresAt = Date.parse(payload.expires_at);
  const currentTime = Date.now();
  if (
    !Number.isFinite(createdAt)
    || !Number.isFinite(expiresAt)
    || createdAt > currentTime + 60_000
    || createdAt < currentTime - 10 * 60 * 1000
    || expiresAt <= currentTime + 5 * 60 * 1000
    || expiresAt <= createdAt
    || expiresAt - createdAt > 60 * 60 * 1000
  ) {
    throw new Error("The live-user session fixture has an unsafe lifetime.");
  }
  const parseSession = (value: unknown, label: string): QaBrowserSession => {
    if (!value || typeof value !== "object") {
      throw new Error(`${label} must be an object.`);
    }
    const candidate = value as Record<string, unknown>;
    if (
      !hasExactKeys(candidate, ["user_id", "session_id", "token"])
      || typeof candidate.user_id !== "string"
      || !isCanonicalUuid(candidate.user_id)
      || typeof candidate.session_id !== "string"
      || !isCanonicalUuid(candidate.session_id)
      || typeof candidate.token !== "string"
      || !/^[A-Za-z0-9_-]{64,128}$/u.test(candidate.token)
    ) {
      throw new Error(`${label} has an invalid session schema.`);
    }
    return {
      userId: candidate.user_id,
      sessionId: candidate.session_id,
      token: candidate.token,
    };
  };
  const rosterSessions = payload.roster_sessions.map((value, index) => (
    parseSession(value, `roster_sessions[${index}]`)
  ));
  const workflowPlayer = parseSession(payload.workflow_player, "workflow_player");
  const allSessions = [...rosterSessions, workflowPlayer];
  if (
    new Set(allSessions.map((value) => value.userId)).size !== 14
    || new Set(allSessions.map((value) => value.sessionId)).size !== 14
    || new Set(allSessions.map((value) => value.token)).size !== 14
  ) {
    throw new Error("The live-user session fixture identities must be unique.");
  }
  return {
    marker,
    cookieName: payload.cookie_name,
    expiresAt,
    rosterSessions,
    workflowPlayer,
  };
}

function isCanonicalUuid(value: string): boolean {
  return /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/u.test(value);
}

function hasExactKeys(
  value: Record<string, unknown>,
  expected: readonly string[],
): boolean {
  const actual = Object.keys(value);
  return actual.length === expected.length
    && expected.every((key) => Object.prototype.hasOwnProperty.call(value, key));
}

function loadInventory(sessions: QaSessions): QaInventory {
  if (!/^liveqa-[a-z0-9-]{6,56}$/u.test(marker)) {
    throw new Error("PLATFORM_LIVE_USER_QA_MARKER has an invalid liveqa marker.");
  }
  const target = inventoryPath();
  assertQaRunnerStateParent(target);
  const metadata = fs.lstatSync(target);
  if (
    metadata.isSymbolicLink()
    || !metadata.isFile()
    || metadata.uid !== qaRunnerUid
    || (metadata.mode & 0o777) !== 0o600
    || metadata.size > 64 * 1024
  ) {
    throw new Error("The preseeded QA inventory must be a runner-owned 0600 regular file.");
  }
  const payload = JSON.parse(fs.readFileSync(target, "utf8")) as Record<string, unknown>;
  if (
    !hasExactKeys(payload, [
      "version",
      "marker",
      "user_ids",
      "tournament_ids",
      "media_ids",
    ])
    || payload.version !== 1
    || payload.marker !== marker
    || !Array.isArray(payload.user_ids)
    || !Array.isArray(payload.tournament_ids)
    || !Array.isArray(payload.media_ids)
    || payload.tournament_ids.length !== 0
    || payload.media_ids.length !== 0
    || payload.user_ids.length !== 14
    || payload.user_ids.some((value) => typeof value !== "string" || !isCanonicalUuid(value))
  ) {
    throw new Error("The preseeded QA inventory has an unexpected schema.");
  }
  const expectedIds = new Set([
    ...sessions.rosterSessions.map((session) => session.userId),
    sessions.workflowPlayer.userId,
  ]);
  const actualIds = new Set(payload.user_ids as string[]);
  if (
    actualIds.size !== 14
    || [...actualIds].some((id) => !expectedIds.has(id))
  ) {
    throw new Error("The preseeded QA inventory does not exactly match the browser sessions.");
  }
  return payload as QaInventory;
}

function inventoryPath(): string {
  const configuredPath = process.env.PLATFORM_LIVE_USER_QA_INVENTORY;
  if (!configuredPath || !path.isAbsolute(configuredPath)) {
    throw new Error("PLATFORM_LIVE_USER_QA_INVENTORY must be an absolute path.");
  }
  return configuredPath;
}

function requireQaRunnerUid(): number {
  const configured = process.env.PLATFORM_LIVE_USER_QA_UID;
  if (!configured || !/^[1-9][0-9]{0,9}$/u.test(configured)) {
    throw new Error("PLATFORM_LIVE_USER_QA_UID must identify a non-root runner.");
  }
  const expectedUid = Number(configured);
  if (
    !Number.isSafeInteger(expectedUid)
    || typeof process.geteuid !== "function"
    || process.geteuid() === 0
    || process.geteuid() !== expectedUid
  ) {
    throw new Error("Live-user Playwright must run as the exact non-root QA runner.");
  }
  return expectedUid;
}

function assertQaRunnerStateParent(target: string) {
  const parent = path.dirname(target);
  const metadata = fs.lstatSync(parent);
  if (
    metadata.isSymbolicLink()
    || !metadata.isDirectory()
    || metadata.uid !== qaRunnerUid
    || (metadata.mode & 0o777) !== 0o700
    || fs.realpathSync(parent) !== parent
  ) {
    throw new Error("The live-user QA state directory must be runner-owned 0700 without symlinks.");
  }
}

function writeInventory(inventory: QaInventory) {
  const target = inventoryPath();
  const metadata = fs.lstatSync(target);
  if (
    metadata.isSymbolicLink()
    || !metadata.isFile()
    || metadata.uid !== qaRunnerUid
    || (metadata.mode & 0o777) !== 0o600
  ) {
    throw new Error("Refusing to replace an unsafe QA inventory.");
  }
  const parent = path.dirname(target);
  const temporary = path.join(
    parent,
    `.${path.basename(target)}.${randomUUID()}.tmp`,
  );
  let descriptor: number | undefined;
  try {
    descriptor = fs.openSync(
      temporary,
      fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_WRONLY,
      0o600,
    );
    fs.fchmodSync(descriptor, 0o600);
    fs.writeFileSync(descriptor, `${JSON.stringify(inventory)}\n`, "utf8");
    fs.fsyncSync(descriptor);
    fs.closeSync(descriptor);
    descriptor = undefined;
    fs.renameSync(temporary, target);
    const parentDescriptor = fs.openSync(
      parent,
      fs.constants.O_RDONLY | fs.constants.O_DIRECTORY,
    );
    try {
      fs.fsyncSync(parentDescriptor);
    } finally {
      fs.closeSync(parentDescriptor);
    }
  } finally {
    if (descriptor !== undefined) {
      fs.closeSync(descriptor);
    }
    if (fs.existsSync(temporary)) {
      fs.unlinkSync(temporary);
    }
  }
}

function recordInventoryId(
  inventory: QaInventory,
  field: "tournament_ids" | "media_ids",
  id: string,
) {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/u.test(id)) {
    throw new Error(`The ${field} response did not contain a canonical UUID.`);
  }
  if (!inventory[field].includes(id)) {
    inventory[field].push(id);
    writeInventory(inventory);
  }
}

async function authenticateQaContext(
  context: import("@playwright/test").BrowserContext,
  cookieName: string,
  session: QaBrowserSession,
  expiresAt: number,
) {
  await context.addCookies([{
    name: cookieName,
    value: session.token,
    url: origin,
    httpOnly: true,
    secure: true,
    sameSite: "Lax",
    expires: Math.floor(expiresAt / 1000),
  }]);
  const response = await context.request.get(`${origin}/api/v1/auth/session`);
  if (response.status() !== 200) {
    throw new Error("The short-lived live-user session fixture was rejected.");
  }
  const payload = await response.json() as { id?: unknown };
  if (payload.id !== session.userId) {
    throw new Error("The live-user session resolved to an unexpected user.");
  }
}

async function logoutQaAccount(
  context: import("@playwright/test").BrowserContext,
  options: { allowUnauthenticated?: boolean } = {},
) {
  const csrfResponse = await context.request.get(`${origin}/api/v1/auth/csrf`);
  if (options.allowUnauthenticated && csrfResponse.status() === 401) {
    return;
  }
  if (csrfResponse.status() !== 200) {
    throw new Error("Roster QA logout could not obtain a CSRF token.");
  }
  const csrf = await csrfResponse.json() as { csrf_token?: unknown };
  if (typeof csrf.csrf_token !== "string") {
    throw new Error("Roster QA logout received an invalid CSRF response.");
  }
  const logoutResponse = await context.request.post(`${origin}/api/v1/auth/logout`, {
    headers: {
      Origin: origin,
      "X-CSRF-Token": csrf.csrf_token,
    },
  });
  if (
    logoutResponse.status() !== 204
    && !(options.allowUnauthenticated && logoutResponse.status() === 401)
  ) {
    throw new Error(`Roster QA logout returned unexpected status ${logoutResponse.status()}.`);
  }
  if (logoutResponse.status() === 204) {
    const sessionResponse = await context.request.get(`${origin}/api/v1/auth/session`);
    if (sessionResponse.status() !== 401) {
      throw new Error("Roster QA logout left an authenticated session active.");
    }
  }
}

async function assertManualBracketRefresh(
  organizerContext: import("@playwright/test").BrowserContext,
  playerPage: import("@playwright/test").Page,
  slug: string,
) {
  const bracket = await apiJson<{
    revision: number;
    matches: Array<{ id: string; round_number: number }>;
  }>(organizerContext, "bracket_read", `/tournaments/${slug}/bracket?teams_view=summary`, undefined);
  const openingMatch = bracket.matches.find((match) => match.round_number === 1);
  expect(openingMatch).toBeTruthy();
  const scheduledAt = new Date(Date.now() + 60 * 60 * 1000).toISOString();
  let backgroundBracketRequests = 0;
  const recordBackgroundBracketRequest = (request: import("@playwright/test").Request) => {
    const url = new URL(request.url());
    if (
      request.method() === "GET"
      && url.pathname.startsWith(`/api/v1/tournaments/${slug}/bracket`)
    ) {
      backgroundBracketRequests += 1;
    }
  };
  playerPage.on("request", recordBackgroundBracketRequest);

  try {
    await apiJson(
      organizerContext,
      "match_schedule",
      `/tournaments/${slug}/matches/${openingMatch!.id}/schedule`,
      {
        scheduled_at: scheduledAt,
        expected_revision: bracket.revision,
      },
    );
    // Keep the live contract's two-second no-refresh window while advancing
    // browser timers deterministically; any interval-based refresh still runs.
    await playerPage.clock.runFor(2_000);
    expect(backgroundBracketRequests).toBe(0);

    await navigatePageAfterPendingPostFetches(
      playerPage,
      (timeout) => playerPage.reload({ timeout }),
    );
    await expect(playerPage).toHaveURL(
      `${origin}/tournaments/${encodeURIComponent(slug)}/bracket`,
    );
    await expect(playerPage.getByTestId("bracket-shell")).toBeVisible();
    const expectedScheduledAt = Date.parse(scheduledAt);
    await expect.poll(async () => (
      playerPage.locator("time[datetime]").evaluateAll(
        (elements, expectedTimestamp) => elements.some((element) => {
          const value = element.getAttribute("datetime");
          const actualScheduledAt = value ? Date.parse(value) : Number.NaN;
          return Number.isFinite(actualScheduledAt)
            && Math.abs(actualScheduledAt - expectedTimestamp) <= 5_000;
        }),
        expectedScheduledAt,
      )
    )).toBe(true);
  } finally {
    playerPage.off("request", recordBackgroundBracketRequest);
  }
}

async function csrfToken(context: import("@playwright/test").BrowserContext) {
  const cached = csrfTokens.get(context);
  if (cached) {
    return cached;
  }
  const response = await context.request.get(`${origin}/api/v1/auth/csrf`);
  if (response.status() !== 200) {
    throw new Error("Live-user QA could not obtain a CSRF token.");
  }
  const payload = await response.json() as { csrf_token?: unknown };
  if (typeof payload.csrf_token !== "string") {
    throw new Error("Live-user QA received an invalid CSRF token response.");
  }
  csrfTokens.set(context, payload.csrf_token);
  return payload.csrf_token;
}

async function apiJson<T = Record<string, unknown>>(
  context: import("@playwright/test").BrowserContext,
  operation: UserApiOperation,
  path: string,
  data: unknown,
): Promise<T> {
  latestApiFailure = null;
  const contract = LiveCountReporter.USER_API_OPERATION_CONTRACTS[operation];
  if (!contract) throw new Error("Live-user QA API operation is not allowlisted.");
  const { method, expected_status: expected } = contract;
  const captureAllowed = LiveCountReporter.matchesLiveUserApiOperation(
    operation,
    method,
    path,
  );
  const headers: Record<string, string> = {
    "X-Platform-QA-Phase": `live_user_${marker}`,
  };
  if (!["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase())) {
    headers.Origin = origin;
    headers["X-CSRF-Token"] = await csrfToken(context);
  }
  let response: Awaited<ReturnType<typeof context.request.fetch>>;
  try {
    response = await context.request.fetch(`${origin}/api/v1${path}`, {
      method,
      data,
      headers,
    });
  } catch {
    throw liveUserApiFailure("request_error", operation, method, expected, null, captureAllowed);
  }
  if (response.status() !== expected) {
    throw liveUserApiFailure(
      "unexpected_status",
      operation,
      method,
      expected,
      response.status(),
      captureAllowed,
    );
  }
  if (response.status() === 204) return {} as T;
  try {
    return await response.json() as T;
  } catch {
    throw liveUserApiFailure(
      "invalid_json",
      operation,
      method,
      expected,
      response.status(),
      captureAllowed,
    );
  }
}

function liveUserApiFailure(
  kind: UserApiFailureKind,
  operation: UserApiOperation,
  method: "GET" | "POST" | "PATCH",
  expectedStatus: number,
  actualStatus: number | null,
  captureAllowed: boolean,
): Error {
  const error = new Error(LiveCountReporter.userApiFailureMessage(kind));
  if (!captureAllowed) {
    latestApiFailure = null;
    return error;
  }
  const sourceLocation = userApiHelperLocation(error.stack);
  latestApiFailure = {
    kind,
    operation,
    method,
    expected_status: expectedStatus,
    actual_status: actualStatus,
    source_file: sourceLocation?.file ?? null,
    source_line: sourceLocation?.line ?? null,
    source_column: sourceLocation?.column ?? null,
  };
  return error;
}

function userApiHelperLocation(stack: string | undefined) {
  if (typeof stack !== "string" || stack.length > 16_384) return null;
  for (const line of stack.split(/\r?\n/u).slice(0, 32)) {
    const match = line.match(/\((.+\/tests\/smoke\/live-user-journey\.spec\.ts):([1-9][0-9]{0,4}):([1-9][0-9]{0,4})\)$/u);
    if (!match) continue;
    const relative = path.relative(process.cwd(), path.resolve(match[1])).split(path.sep).join("/");
    if (relative !== "tests/smoke/live-user-journey.spec.ts") return null;
    const sourceLine = Number(match[2]);
    const sourceColumn = Number(match[3]);
    if (sourceLine > 10_000 || sourceColumn > 10_000) return null;
    return { file: relative, line: sourceLine, column: sourceColumn };
  }
  return null;
}

async function pollAssignment(context: import("@playwright/test").BrowserContext, slug: string) {
  const deadline = Date.now() + 60_000;
  while (Date.now() < deadline) {
    const state = await apiJson<{ latest_run: { id: string; status: string; teams: unknown[] } | null }>(
      context,
      "assignment_state",
      `/tournaments/${slug}/deadlock/auto-assignment`,
      undefined,
    );
    if (
      state.latest_run
      && ["generated", "draft"].includes(state.latest_run.status)
      && state.latest_run.teams.length === 2
    ) {
      return state.latest_run;
    }
    if (state.latest_run && ["failed", "cancelled"].includes(state.latest_run.status)) {
      throw new Error(`Assignment ended with status ${state.latest_run.status}.`);
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error("Timed out waiting for a two-team assignment.");
}

async function screenshot(
  page: import("@playwright/test").Page,
  testInfo: import("@playwright/test").TestInfo,
  name: string
) {
  if (testInfo.project.name === "live-webkit-mobile") {
    return;
  }
  await page.screenshot({
    animations: "allow",
    caret: "initial",
    fullPage: true,
    path: testInfo.outputPath(`${name}.png`),
  });
}
