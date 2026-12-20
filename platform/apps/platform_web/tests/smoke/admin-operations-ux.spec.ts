import { expect, test, type Page, type Route } from "@playwright/test";

const banToken = "a".repeat(64);
const now = "2026-12-20T12:00:00Z";

function analytics(attentionTotal: number, criticalTotal: number) {
  return {
    generated_at: now,
    users_total: 4,
    active_users: 4,
    verified_users: 4,
    steam_linked_users: 1,
    player_profiles_total: 1,
    deadlock_profiles_total: 1,
    tournaments_total: 2,
    active_tournaments: 1,
    completed_tournaments: 0,
    tournaments_attention_total: attentionTotal,
    tournaments_critical_attention_total: criticalTotal,
    public_tournaments: 1,
    invite_only_tournaments: 1,
    average_active_participants_per_tournament: 1,
    participants_total: 1,
    active_participants: 1,
    assigned_participants: 0,
    unassigned_participants: 1,
    participant_profile_coverage_percent: 100,
    teams_total: 0,
    rostered_members_total: 0,
    locked_rosters: 0,
    matches_total: 0,
    scheduled_matches: 0,
    live_matches: 0,
    completed_matches: 0,
    cancelled_matches: 0,
    assignment_runs_total: 0,
    current_assignment_runs: 0,
    ready_rounds_total: 0,
    active_ready_rounds: 0,
    captain_rounds_total: 0,
    active_captain_rounds: 0,
    automation_failures_total: 0,
    tournaments_with_automation_failures: 0,
    audit_events_total: 1,
    audit_events_24h: 1,
    audit_events_7d: 1,
    preprod_test_runs_total: 0,
    preprod_test_users_total: 0,
    user_status_distribution: [],
    tournament_status_distribution: [],
    tournament_visibility_distribution: [],
    participant_status_distribution: [],
    match_status_distribution: [],
    assignment_status_distribution: [],
    ready_round_status_distribution: [],
    captain_round_status_distribution: [],
    rank_distribution: [],
    active_participant_rank_distribution: [],
    activity: []
  };
}

function tournament(slug: string, visibility = "public") {
  return {
    id: `t-${slug}`,
    slug,
    name: slug === "invite-only" ? "Закрытый турнир" : "Открытый турнир",
    description: "",
    visibility,
    status: "registration_open",
    format_slug: "solo",
    organizer_user_id: "user-owner",
    organizer_display_name: "Организатор",
    participant_count: 1,
    max_participants: 16,
    allowed_ranks: [],
    has_locked_deadlock_roster: false,
    created_at: now,
    available_next_statuses: ["registration_closed"],
    match_count: 0,
    latest_round_number: null,
    unfinished_match_count: 0,
    completed_match_count: 0,
    cancelled_match_count: 0,
    admin_override_warning: null,
    admin_recovery_hint: null,
    attention_reasons: visibility === "invite_only" ? ["invite_only_visibility"] : [],
    attention_severity: visibility === "invite_only" ? "informational" : null
  };
}

type TestParticipant = {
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
  capabilities: { can_remove: boolean; can_change_status: boolean; blocked_reason: string | null };
  tournament_participation_ban: null;
};

type TestUser = {
  id: string;
  email: string;
  display_name: string;
  status: string;
  created_at: string;
  roles: string[];
  can_create_public_tournaments: boolean;
  public_tournament_credits: number;
  private_tournament_credits: number;
  steam_linked: boolean;
  has_password: boolean;
  tournament_banned: boolean;
  capabilities: { can_change_admin_role: boolean };
};

function participant(id: string, userId: string, status = "registered"): TestParticipant {
  return {
    id,
    tournament_id: "t-outside-page",
    user_id: userId,
    display_name: userId === "user-target" ? "Участник турнира" : "Новый участник",
    handle: null,
    status,
    entry_type: "solo",
    team_name: null,
    moderation_note: null,
    moderated_at: null,
    moderated_by_user_id: null,
    created_at: now,
    available_statuses: ["registered", "confirmed", "checked_in", "withdrawn", "disqualified"],
    capabilities: { can_remove: status !== "disqualified", can_change_status: true, blocked_reason: null },
    tournament_participation_ban: null
  };
}

function user(id: string, name: string): TestUser {
  return {
    id,
    email: `${id}@example.test`,
    display_name: name,
    status: "active",
    created_at: now,
    roles: [],
    can_create_public_tournaments: false,
    public_tournament_credits: 0,
    private_tournament_credits: 0,
    steam_linked: false,
    has_password: true,
    tournament_banned: false,
    capabilities: { can_change_admin_role: true }
  };
}

function pageHeaders(total: number, limit: number, offset: number, hasMore: boolean) {
  return {
    "X-Total-Count": String(total),
    "X-Limit": String(limit),
    "X-Offset": String(offset),
    "X-Has-More": String(hasMore)
  };
}

async function setAdminCookie(page: Page) {
  await page.context().addCookies([{
    name: "deadlock_platform_session",
    value: "admin-operations-smoke",
    url: "http://127.0.0.1:3100"
  }]);
}

async function fulfillJson(route: Route, status: number, body: unknown, headers: Record<string, string> = {}) {
  await route.fulfill({ status, contentType: "application/json", headers, body: JSON.stringify(body) });
}

test("attention queue keeps informational private tournaments when critical total is zero", async ({ page }) => {
  await setAdminCookie(page);
  let attentionFails = true;
  await page.route("**/api/v1/admin/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === "/api/v1/admin/overview") {
      await fulfillJson(route, 200, {
        users_total: 4,
        tournaments_total: 2,
        tournaments_attention_total: 1,
        audit_events_total: 1,
        analytics: analytics(1, 0)
      });
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments" && url.searchParams.get("attention") === "true") {
      if (attentionFails) {
        attentionFails = false;
        await fulfillJson(route, 503, { detail: "Очередь временно недоступна." });
        return;
      }
      await fulfillJson(route, 200, [tournament("invite-only", "invite_only")], pageHeaders(2, 5, 0, true));
      return;
    }
    await fulfillJson(route, 404, { detail: "Unknown test route." });
  });

  await page.goto("/platform-ops");
  const nav = page.getByLabel("Навигация админ-панели");
  await expect(nav.getByRole("button", { name: "Пользователи" })).toBeVisible();
  const dashboard = page.getByTestId("admin-dashboard");
  await expect(dashboard).toBeVisible();
  await expect(dashboard.getByRole("alert")).toContainText("Очередь временно недоступна.");

  await dashboard.getByRole("button", { name: "Повторить", exact: true }).click();
  const queue = dashboard.locator(".ops-attention-panel");
  await expect(queue.getByText("Для сведения")).toBeVisible();
  await expect(queue.getByText("Турнир доступен по приглашению")).toBeVisible();
  await expect(queue.getByText("Критичных: 0")).toBeVisible();
  await expect(queue.getByText("Критичных сигналов нет", { exact: true })).toHaveCount(0);
  // The endpoint total is authoritative when the overview aggregate is stale.
  await expect(queue.locator(".ops-panel-footer strong")).toHaveText("2");
  if ((page.viewportSize()?.width ?? 1440) <= 880) {
    await expect(nav.getByRole("button", { name: "Пользователи" })).toContainText("Пользователи");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
  }
});

test("direct tournament and participant links preserve selection, status, and global ban controls", async ({ page }) => {
  await setAdminCookie(page);
  const selectedParticipant = participant("participant-direct", "user-target");
  let addedParticipant: TestParticipant = participant("participant-new", "user-candidate");
  let participants = [selectedParticipant];
  let banned = false;
  let participantPatchCount = 0;
  let banPostCount = 0;
  let banDeleteCount = 0;
  let targetUser = user("user-target", "Участник турнира");

  await page.route("**/api/v1/admin/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();

    if (url.pathname === "/api/v1/admin/overview") {
      await fulfillJson(route, 200, { users_total: 2, tournaments_total: 1, tournaments_attention_total: 0, audit_events_total: 0, analytics: analytics(0, 0) });
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments" && url.searchParams.get("attention") === "true") {
      await fulfillJson(route, 200, [], pageHeaders(0, 5, 0, false));
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments" && method === "GET") {
      await fulfillJson(route, 200, [], pageHeaders(1, 25, 0, false));
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments/outside-page" && method === "GET") {
      await fulfillJson(route, 200, tournament("outside-page"));
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments/outside-page/participants" && method === "GET") {
      const selectedId = url.searchParams.get("participant_id");
      if (selectedId) {
        const row = participants.find((item) => item.id === selectedId) ?? selectedParticipant;
        await fulfillJson(route, 200, { items: [row], total: 1, limit: 1, offset: 0, has_more: false, capabilities: { can_add: true, blocked_reason: null } });
        return;
      }
      await fulfillJson(route, 200, { items: participants, total: participants.length, limit: 25, offset: 0, has_more: false, capabilities: { can_add: true, blocked_reason: null } });
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments/outside-page/participants" && method === "POST") {
      const body = request.postDataJSON() as { user_id: string; entry_type: string; team_name: null; note: string };
      expect(body).toEqual({ user_id: "user-candidate", entry_type: "solo", note: "Исправление регистрации", team_name: null });
      participants = [...participants, addedParticipant];
      await fulfillJson(route, 201, addedParticipant);
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments/outside-page/participants/participant-new" && method === "PATCH") {
      const body = request.postDataJSON() as { status: string; moderation_note: string };
      expect(body).toEqual({ status: "confirmed", moderation_note: "Подтверждена проверка заявки" });
      participantPatchCount += 1;
      addedParticipant = { ...addedParticipant, status: "confirmed", moderation_note: body.moderation_note };
      participants = participants.map((item) => item.id === addedParticipant.id ? addedParticipant : item);
      await fulfillJson(route, 200, addedParticipant);
      return;
    }
    if (url.pathname === "/api/v1/admin/users" && method === "GET") {
      if (url.searchParams.has("search")) {
        const offset = Number(url.searchParams.get("offset") ?? "0");
        const candidatePage = offset === 0
          ? [user("user-candidate", "Новый участник"), ...Array.from({ length: 9 }, (_, index) => user(`user-extra-${index + 1}`, `Кандидат ${index + 1}`))]
          : [user("user-candidate-11", "Кандидат 11"), user("user-candidate-12", "Кандидат 12")];
        await fulfillJson(route, 200, candidatePage, pageHeaders(12, 10, offset, offset + candidatePage.length < 12));
      } else {
        await fulfillJson(route, 200, [], pageHeaders(2, 25, 0, false));
      }
      return;
    }
    if (url.pathname === "/api/v1/admin/users/user-target" && method === "GET") {
      await fulfillJson(route, 200, targetUser);
      return;
    }
    if (url.pathname === "/api/v1/admin/users/user-target/tournament-ban" && method === "GET") {
      const reference = {
        participant_id: "participant-direct",
        tournament_id: "t-outside-page",
        slug: "outside-page",
        name: "Открытый турнир",
        tournament_status: "registration_open",
        participant_status: selectedParticipant.status,
        effect: banned ? "unchanged" : "disqualified",
        reason: null,
        resolution: banned ? "Сохранено в истории" : "Статус будет изменён на «дисквалифицирован»"
      };
      await fulfillJson(route, 200, {
        user_id: "user-target",
        active: banned,
        reason: banned ? "Повторное нарушение правил" : null,
        created_at: banned ? now : null,
        changed_at: banned ? now : null,
        actor_user_id: "admin-user",
        preview_token: banToken,
        requires_confirmation: true,
        active_participation_count: banned ? 0 : 1,
        planned_participations: banned ? [] : [reference],
        remaining_participations: [],
        changed_participations: banned ? 1 : 0,
        capabilities: { can_ban: !banned, can_unban: banned, blocked_reason: null }
      });
      return;
    }
    if (url.pathname === "/api/v1/admin/users/user-target/tournament-ban" && (method === "POST" || method === "DELETE")) {
      const body = request.postDataJSON() as { reason: string; preview_token: string; confirmed: boolean };
      expect(body.preview_token).toBe(banToken);
      expect(body.confirmed).toBe(true);
      if (method === "POST") {
        expect(body.reason).toBe("Повторное нарушение правил");
        banPostCount += 1;
        banned = true;
      } else {
        expect(body.reason).toBe("Запрет снят после проверки");
        banDeleteCount += 1;
        banned = false;
      }
      await fulfillJson(route, 200, {
        user_id: "user-target",
        active: banned,
        reason: banned ? body.reason : null,
        created_at: banned ? now : null,
        changed_at: now,
        actor_user_id: "admin-user",
        preview_token: banToken,
        requires_confirmation: true,
        active_participation_count: banned ? 0 : 0,
        planned_participations: [],
        remaining_participations: [],
        changed_participations: banned ? 1 : 0,
        capabilities: { can_ban: !banned, can_unban: banned, blocked_reason: null }
      });
      return;
    }
    if (url.pathname === "/api/v1/admin/users/user-target/admin-role" && method === "PATCH") {
      const body = request.postDataJSON() as { is_admin: boolean; note: string };
      expect(body).toEqual({ is_admin: true, note: "Назначение для сопровождения турниров" });
      targetUser = { ...targetUser, roles: ["admin"] };
      await fulfillJson(route, 200, targetUser);
      return;
    }
    await fulfillJson(route, 404, { detail: `Unknown test route: ${method} ${url.pathname}` });
  });

  await page.goto("/platform-ops?view=tournaments&tournament=outside-page&participant=participant-direct");
  await expect(page.getByTestId("admin-tournament-inspector").getByRole("heading", { level: 2 })).toHaveText("Открытый турнир");
  await expect(page.getByTestId("admin-participant-inspector").getByRole("heading", { level: 3 })).toHaveText("Участник турнира");
  await expect(page.getByTestId("admin-participant-status-value")).toHaveValue("registered");
  expect(new URL(page.url()).searchParams.get("participant")).toBe("participant-direct");

  const statusControl = page.getByTestId("admin-participant-status-value");
  await statusControl.focus();
  await page.keyboard.press("Tab");
  await expect(page.getByTestId("admin-participant-status-note")).toBeFocused();

  await page.getByTestId("admin-participant-user-search").fill("Новый участник");
  await expect(page.getByTestId("admin-participant-user-select")).toBeVisible();
  await expect(page.getByText("Найдено: 12; показано: 10.")).toBeVisible();
  await page.getByTestId("admin-participant-user-more").click();
  await expect(page.getByText("Найдено: 12; показано: 12.")).toBeVisible();
  await expect(page.getByTestId("admin-participant-user-select")).toContainText("Кандидат 12");
  await page.getByTestId("admin-participant-user-select").selectOption("user-candidate");
  await page.getByTestId("admin-participant-add-note").fill("Исправление регистрации");
  await page.getByTestId("admin-participant-add").click();
  await expect(page.getByTestId("admin-participant-inspector").getByRole("heading", { level: 3 })).toHaveText("Новый участник");
  expect(new URL(page.url()).searchParams.get("participant")).toBe("participant-new");

  await page.getByTestId("admin-participant-status-value").selectOption("confirmed");
  await page.getByTestId("admin-participant-status-note").fill("Подтверждена проверка заявки");
  await page.getByTestId("admin-participant-save-status").click();
  await expect.poll(() => participantPatchCount).toBe(1);
  await expect(page.getByTestId("admin-participant-inspector").getByText("Статус заявки пользователя Новый участник изменён.")).toBeVisible();
  await page.goBack();
  await expect.poll(() => new URL(page.url()).searchParams.get("participant")).toBe("participant-direct");
  await page.goForward();
  await expect.poll(() => new URL(page.url()).searchParams.get("participant")).toBe("participant-new");
  await expect(page.getByTestId("admin-participant-inspector").getByRole("heading", { level: 3 })).toHaveText("Новый участник");

  const mobileBack = page.getByTestId("admin-participant-inspector").getByRole("button", { name: "Назад к списку" });
  if ((page.viewportSize()?.width ?? 1440) <= 880) {
    await expect(mobileBack).toBeVisible();
    await mobileBack.focus();
    await page.keyboard.press("Enter");
    await expect.poll(() => new URL(page.url()).searchParams.has("participant")).toBe(false);
    const participantRecord = page.getByTestId("admin-participant-participant-new").getByRole("button");
    await participantRecord.focus();
    await page.keyboard.press("Enter");
    await expect.poll(() => new URL(page.url()).searchParams.get("participant")).toBe("participant-new");
  } else {
    await expect(mobileBack).toBeHidden();
  }

  // Open a selected account directly to verify ID hydration outside the current page.
  await page.goto("/platform-ops?view=users&user=user-target");
  await expect(page.getByTestId("admin-user-inspector").getByRole("heading", { level: 2 })).toHaveText("Участник турнира");
  await expect(page.getByTestId("admin-tournament-ban").getByText("Текущих заявок: 1")).toBeVisible();
  await page.getByTestId("admin-tournament-ban-reason").fill("Повторное нарушение правил");
  await page.getByTestId("admin-tournament-ban-confirm").check();
  await page.getByTestId("admin-tournament-ban-submit").click();
  await expect(page.getByTestId("admin-tournament-ban").getByText("Запрет установлен. Прекращено заявок: 1; осталось в турнирах с закрытым составом: 0.")).toBeVisible();
  await expect.poll(() => banPostCount).toBe(1);

  await page.getByTestId("admin-tournament-ban-reason").fill("Запрет снят после проверки");
  await page.getByTestId("admin-tournament-ban-confirm").check();
  await page.getByTestId("admin-tournament-ban-submit").click();
  await expect(page.getByTestId("admin-tournament-ban").getByText("Запрет на участие снят. Прежние заявки не восстановлены.")).toBeVisible();
  await expect.poll(() => banDeleteCount).toBe(1);

  await page.getByTestId("admin-toggle-admin-role").click();
  const roleConfirmation = page.getByTestId("admin-role-confirmation");
  await expect(roleConfirmation).toBeVisible();
  await expect(roleConfirmation.getByText("Аккаунт: Участник турнира · user-target@example.test")).toBeVisible();
  await roleConfirmation.locator("textarea").fill("Назначение для сопровождения турниров");
  await roleConfirmation.getByRole("button", { name: "Подтвердить выдачу роли" }).click();
  await expect(page.getByTestId("admin-user-inspector").getByText("Админ", { exact: true })).toBeVisible();
  await expectNoPageOverflow(page);
});

test("preprod cleanup requires a scope preview, exact phrase, and audit reason", async ({ page }) => {
  await setAdminCookie(page);
  let cleanupCalls = 0;
  let cleanupCommitted = false;
  let listRefreshFailures = 0;
  await page.route("**/api/v1/admin/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    if (url.pathname === "/api/v1/admin/overview") {
      await fulfillJson(route, 200, { users_total: 1, tournaments_total: 1, tournaments_attention_total: 0, audit_events_total: 0, analytics: analytics(0, 0) });
      return;
    }
    if (url.pathname === "/api/v1/admin/tournaments" && url.searchParams.get("attention") === "true") {
      await fulfillJson(route, 200, [], pageHeaders(0, 5, 0, false));
      return;
    }
    if (url.pathname === "/api/v1/admin/preprod-test-runs" && method === "GET") {
      if (cleanupCommitted) {
        listRefreshFailures += 1;
        await fulfillJson(route, 503, { detail: "Список прогонов недоступен после очистки." });
        return;
      }
      await fulfillJson(route, 200, [{
        marker: "run-other",
        status: "passed",
        origin: "local smoke",
        requested_users: 3,
        created_users: 3,
        tournaments_created: 1,
        active_participants: 2,
        teams_count: 1,
        matches_count: 0,
        report_path: null,
        report: {},
        cleanup_state: {},
        started_at: now,
        finished_at: now,
        created_at: now,
        updated_at: now
      }], pageHeaders(21, 20, 0, true));
      return;
    }
    if (url.pathname === "/api/v1/admin/preprod-test-runs/run-hidden" && method === "GET") {
      await fulfillJson(route, 200, {
        marker: "run-hidden",
        status: "passed",
        origin: "CI",
        requested_users: 2,
        created_users: 2,
        tournaments_created: 1,
        active_participants: 1,
        teams_count: 1,
        matches_count: 1,
        report_path: null,
        report: {},
        cleanup_state: {},
        started_at: now,
        finished_at: now,
        created_at: now,
        updated_at: now
      });
      return;
    }
    if (url.pathname === "/api/v1/admin/preprod-test-runs/cleanup/preview" && method === "POST") {
      expect(request.postDataJSON()).toEqual({ scope: "marker", marker: "run-hidden" });
      await fulfillJson(route, 200, {
        scope: "marker",
        marker: "run-hidden",
        scope_fingerprint: "b".repeat(64),
        capabilities: { can_cleanup: true },
        markers: ["run-hidden"],
        runs_count: 1,
        users_count: 2,
        tournaments_count: 1,
        participants_count: 1,
        active_participants_count: 1,
        teams_count: 1,
        team_members_count: 1,
        matches_count: 1,
        audit_logs_count: 4
      });
      return;
    }
    if (url.pathname === "/api/v1/admin/preprod-test-runs/run-hidden/cleanup" && method === "POST") {
      const payload = request.postDataJSON() as { confirm: string; note: string; scope_fingerprint: string };
      expect(payload).toEqual({ confirm: "DELETE_TEST_DATA", note: "Очистка завершённого прогона", scope_fingerprint: "b".repeat(64) });
      cleanupCalls += 1;
      cleanupCommitted = true;
      await fulfillJson(route, 200, { ok: true, runs_updated: 1, tournaments_deleted: 1, users_deleted: 2, audit_logs_deleted: 4, markers: ["run-hidden"], remaining_users: 0, remaining_tournaments: 0 });
      return;
    }
    await fulfillJson(route, 404, { detail: "Unknown test route." });
  });

  await page.goto("/platform-ops?view=preprod&preprod=run-hidden");
  await expect(page.getByTestId("admin-preprod-inspector").getByRole("heading", { level: 2 })).toHaveText("run-hidden");
  await page.getByTestId("admin-preprod-preview-selected").click();
  const preview = page.getByTestId("admin-preprod-cleanup-preview");
  await expect(preview).toBeVisible();
  await expect(preview.getByText("run-hidden", { exact: true })).toBeVisible();
  await expect(preview.getByText("2", { exact: true })).toBeVisible();
  await expect(preview.getByTestId("admin-preprod-cleanup-confirm-button")).toBeDisabled();
  await preview.getByTestId("admin-preprod-cleanup-confirm").fill("DELETE_TEST_DATA");
  await preview.getByTestId("admin-preprod-cleanup-note").fill("Очистка завершённого прогона");
  await expect(preview.getByTestId("admin-preprod-cleanup-confirm-button")).toBeEnabled();
  await preview.getByTestId("admin-preprod-cleanup-confirm-button").click();
  const preprodPage = page.getByTestId("admin-preprod-page");
  await expect(preprodPage.getByText("Очистка завершена: пользователей 2, турниров 1.")).toBeVisible();
  await expect(preprodPage.getByRole("alert")).toContainText("Список прогонов недоступен после очистки.");
  await expect.poll(() => cleanupCalls).toBe(1);
  await expect.poll(() => listRefreshFailures).toBe(1);
  await expect(preprodPage.getByText("Не удалось очистить preprod-данные.", { exact: true })).toHaveCount(0);
  await expect(page.getByTestId("admin-preprod-cleanup-preview")).toHaveCount(0);
  await expectNoPageOverflow(page);
});

async function expectNoPageOverflow(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
}
