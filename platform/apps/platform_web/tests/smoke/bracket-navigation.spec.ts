import { expect, test } from "@playwright/test";

for (const role of ["admin", "owner", "organizer", "player", "guest"]) {
  test(`bracket follows server capabilities for ${role}`, async ({ page }) => {
    await page.context().addCookies([{ name: "bracket-viewer", value: role, url: "http://127.0.0.1:3100" }]);
    await page.goto("/tournaments/bracket-manager-smoke/bracket");
    const count = role === "admin" || role === "owner" ? 1 : 0;
    await expect(page.getByTestId("bracket-score-mode")).toHaveCount(count);
    await expect(page.getByTestId("bracket-schedule-mode")).toHaveCount(count);
    await expect(page.locator(".bracket-pencil")).toHaveCount(0);
  });
}

for (const membership of ["disqualified", "withdrawn", "eliminated", "reserve", "legacy"]) {
  test(`personal tournament controls respect ${membership} membership and preserve roster history`, async ({ page }) => {
    const url = "http://127.0.0.1:3100";
    await page.context().addCookies([
      { name: "deadlock_platform_session", value: "team-member-smoke", url },
      { name: "bracket-viewer", value: "player", url },
      { name: "bracket-membership", value: membership, url },
    ]);
    const inactive = membership === "disqualified" || membership === "withdrawn";
    const reserve = membership === "reserve";
    const personal = page.locator("main button[data-state]");
    await page.goto("/tournaments/bracket-manager-smoke");
    await expect(personal).toHaveAttribute("data-state", inactive ? "observer" : reserve ? "reserve" : "starter");
    await expect(page.getByRole("button", { name: "К моему матчу" })).toHaveCount(inactive ? 0 : 1);
    await expect(page.getByRole("button", { name: "Состав команды", exact: true })).toHaveCount(inactive ? 0 : 1);
    if (inactive) {
      await expect(page.locator("#stage-detail h2")).toHaveText("Только просмотр");
      await expect(page.getByRole("button", { name: "Смотреть сетку" })).toBeVisible();
    } else {
      await expect(personal).toContainText(reserve ? "Вы в запасе" : "Вы в основном составе");
    }

    await page.getByRole("tab", { name: "Сетка" }).click();
    await expect(page.getByTestId("bracket-shell")).toBeVisible();
    // The compact legacy response has neither a team key nor roster members.
    const hasSummaryTeam = !inactive && membership !== "legacy";
    await expect(page.getByRole("button", { name: "Мой матч" })).toHaveCount(hasSummaryTeam ? 1 : 0);
    if (membership === "eliminated") {
      await expect(page.locator('[data-highlight="selected"]')).toHaveAttribute("data-status", "completed");
    }
    await page.getByRole("button", { name: "Состав команды Aqua Wardens" }).first().click();
    const lineup = page.locator(".bracket-squad");
    await expect(lineup).toContainText(reserve ? "VoidRider" : "lisalexy");
    await expect(lineup.locator("em")).toHaveCount(inactive ? 0 : 1);
    if (await page.locator(".all-teams").isVisible()) await page.locator(".all-teams").click();
    await expect(page.getByRole("button", { name: "Моя команда" })).toHaveCount(inactive ? 0 : 1);
    await expect(page.getByText("Ваша команда", { exact: true })).toHaveCount(inactive ? 0 : 1);
  });
}

test("the four-team bracket fits around the center of the play area", async ({ page }) => {
  await page.goto("/tournaments/bracket-manager-smoke/bracket");
  const shell = page.getByTestId("bracket-shell");
  await expect(shell).toHaveAttribute("data-measured", "true");
  await expect(shell.getByTestId("bracket-match")).toHaveCount(3);
  const offset = () => shell.evaluate((el) => {
    const cards = Array.from(el.querySelectorAll('[data-testid="bracket-match"]'), (card) => card.getBoundingClientRect());
    const bounds = el.getBoundingClientRect();
    const top = el.querySelector(".bracket-heads")!.getBoundingClientRect().bottom;
    const bottom = bounds.top + el.clientTop + el.clientHeight;
    return Math.max(
      Math.abs(Math.min(...cards.map((card) => card.left)) + Math.max(...cards.map((card) => card.right))
        - 2 * (bounds.left + el.clientLeft) - el.clientWidth),
      Math.abs(Math.min(...cards.map((card) => card.top)) + Math.max(...cards.map((card) => card.bottom)) - top - bottom)
    ) / 2;
  });
  await expect.poll(offset).toBeLessThanOrEqual(1);
  await page.getByRole("button", { name: "Отдалить" }).click();
  await expect.poll(offset).toBeLessThanOrEqual(1);
});

test.describe("server-rendered manager bracket", () => {
  test.use({ javaScriptEnabled: false });

  test("score and schedule controls stay disabled until hydration", async ({ page }) => {
    await page.goto("/tournaments/bracket-manager-smoke/bracket");
    await expect(page.getByTestId("bracket-shell")).toBeVisible();
    const cards = page.getByTestId("bracket-match");
    await expect(cards).toHaveCount(3);
    await expect(cards.locator("input, .bracket-pencil")).toHaveCount(0);
    await expect(page.getByTestId("bracket-score-mode")).toBeDisabled();
    await expect(page.getByTestId("bracket-schedule-mode")).toBeDisabled();
  });
});

test("scores apply the manager graph, keep drafts on conflict and read once for a legacy response", async ({ page }) => {
  const slug = "bracket-manager-smoke";
  const path = `/api/v1/tournaments/${slug}`;
  const board = await (await page.request.get(`${path}/bracket?teams_view=summary`)).json();
  for (const team of board.teams) team.members = [];
  const revisions: number[] = [];
  const validators: (string | null)[] = [];
  await page.route(`**${path}/bracket?*`, async (route) => {
    validators.push(await route.request().headerValue("if-none-match"));
    await route.fulfill({ json: board, headers: { etag: `W/"board-${board.revision}"` } });
  });
  await page.route(`**${path}/matches/*/report?return_bracket=summary`, async (route) => {
    const request = route.request();
    expect(request.method()).toBe("POST");
    const payload = request.postDataJSON();
    const awayWins = board.revision === 1;
    expect(payload).toEqual({
      expected_revision: board.revision,
      series_score: true,
      home_score: awayWins ? 1 : 2,
      away_score: awayWins ? 2 : 0,
    });
    revisions.push(payload.expected_revision);
    if (revisions.length === 1) {
      await route.fulfill({ status: 409, json: { detail: "Conflict" } });
      return;
    }
    const index = board.revision++;
    const match = board.matches[index];
    expect(new URL(request.url()).pathname).toBe(`${path}/matches/${match.id}/report`);
    Object.assign(match, {
      status: "completed", ready: false,
      score_a: payload.home_score, home_score: payload.home_score,
      score_b: payload.away_score, away_score: payload.away_score,
      winner_side: awayWins ? "away" : "home",
      winner_team_id: awayWins ? match.team_b_id : match.team_a_id,
    });
    const final = board.matches[2];
    if (index === 0) {
      final.team_a_id = match.winner_team_id;
    } else if (index === 1) {
      final.team_b_id = match.winner_team_id;
      final.ready = true;
    } else {
      board.tournament_status = "completed";
      board.capabilities = { can_manage: false, can_report_matches: false, can_schedule_matches: false };
    }
    await route.fulfill({ json: index === 1 ? match : board });
  });
  await page.goto(`/tournaments/${slug}/bracket`);
  const cards = page.getByTestId("bracket-match");
  await page.getByTestId("bracket-score-mode").click();
  const submit = (index: number) => cards.nth(index).locator(".bracket-accept").click();
  await expect(cards.last().locator(".bracket-pencil")).toBeDisabled();
  await cards.first().locator(".bracket-pencil").click();
  await cards.first().getByRole("spinbutton").first().fill("2");
  await cards.first().getByRole("spinbutton").last().fill("0");
  await submit(0);
  await expect(page.locator(".bracket-error")).toBeVisible();
  await expect(cards.first().getByRole("spinbutton").first()).toHaveValue("2");
  await submit(0);
  await expect(cards.last().locator(".team-name-label").first()).toHaveText("Aqua Wardens");
  expect(validators).toEqual([null]);
  await cards.nth(1).locator(".bracket-pencil").click();
  await cards.nth(1).getByRole("spinbutton").first().fill("1");
  await cards.nth(1).getByRole("spinbutton").last().fill("2");
  await submit(1);
  await cards.last().locator(".bracket-pencil").click();
  await expect(cards.last().getByRole("spinbutton").first()).toBeEnabled();
  await expect(cards.last().locator(".team-name-label")).toHaveText(["Aqua Wardens", "Solaris"]);
  expect(validators).toEqual([null, null]); // No validator from the pre-score graph.
  await cards.last().getByRole("spinbutton").first().fill("2");
  await cards.last().getByRole("spinbutton").last().fill("0");
  await submit(2);
  await expect(cards.last().locator(".score-value")).toHaveText(["2", "0"]);
  await expect(cards.locator("input, .bracket-pencil")).toHaveCount(0);
  await expect(page.getByTestId("bracket-score-mode")).toHaveCount(0);
  expect(revisions).toEqual([0, 0, 1, 2]);
  expect(validators).toHaveLength(2);
});

test("an older or incomplete score graph triggers a read and cannot replace a newer board", async ({ page }) => {
  const path = "/api/v1/tournaments/bracket-manager-smoke";
  const board = await (await page.request.get(`${path}/bracket?teams_view=summary`)).json();
  const revisions: number[] = [];
  let reads = 0;
  await page.route(`**${path}/matches/*/report?*`, async (route) => {
    revisions.push(route.request().postDataJSON().expected_revision);
    if (revisions.length === 1) {
      await route.fulfill({ json: { ...board, revision: 1, matches: [] } });
    } else {
      await route.fulfill({ json: { ...board, tournament_status: "completed" } });
    }
  });
  await page.route(`**${path}/bracket?*`, async (route) => {
    reads++;
    await route.fulfill({ json: reads === 1 ? { ...board, revision: 2 }
      : { ...board, revision: 1, tournament_status: "completed" } });
  });
  await page.goto("/tournaments/bracket-manager-smoke/bracket");
  const first = page.getByTestId("bracket-match").first();
  await page.getByTestId("bracket-score-mode").click();
  await first.locator(".bracket-pencil").click();
  await first.getByRole("spinbutton").first().fill("2");
  const submit = first.locator(".bracket-accept");
  await submit.click();
  await expect(submit).toBeEnabled();
  await submit.click();
  await expect(page.locator(".bracket-error")).toBeVisible();
  await expect(submit).toBeEnabled();
  expect(revisions).toEqual([0, 2]);
  expect(reads).toBe(2);
});

test("a conflict with revoked privileges drops the draft and both manager modes", async ({ page }) => {
  const path = "/api/v1/tournaments/bracket-manager-smoke";
  await page.route(`**${path}/matches/*/report?*`, (route) => route.fulfill({ status: 409, json: {} }));
  await page.route(`**${path}/bracket?*`, async (route) => {
    const board = await (await route.fetch()).json();
    board.can_manage = false;
    board.capabilities = { can_manage: false, can_report_matches: false, can_schedule_matches: false };
    await route.fulfill({ json: board });
  });
  await page.goto("/tournaments/bracket-manager-smoke/bracket");
  const first = page.getByTestId("bracket-match").first();
  await page.getByTestId("bracket-score-mode").click();
  await first.locator(".bracket-pencil").click();
  await first.getByRole("spinbutton").first().fill("1");
  await first.locator(".bracket-accept").click();
  await expect(page.locator(".bracket-error")).toBeVisible();
  await expect(page.locator(".grid-manage, .bracket-pencil, .bracket-workline, .series-input")).toHaveCount(0);
  await expect(first.locator(".score-value")).toHaveText(["0", "1"]);
});

for (const status of [401, 403]) {
  test(`manager denial ${status} closes editors before the bracket refresh and stays read-only`, async ({ page }) => {
    const path = "/api/v1/tournaments/bracket-manager-smoke";
    const privateBoard = status === 403;
    const writes: string[] = [];
    const reads: string[] = [];
    let release!: () => void;
    const holdRead = new Promise<void>((resolve) => { release = resolve; });
    const endpoint = privateBoard ? "matches/*/report?*" : "rounds/1/schedule";
    await page.route(`**${path}/${endpoint}`, async (route) => {
      writes.push(route.request().url());
      await route.fulfill({ status, json: { detail: privateBoard ? "Forbidden" : "Authentication required." } });
    });
    await page.route(`**${path}/bracket?*`, async (route) => {
      reads.push(route.request().url());
      await holdRead;
      if (privateBoard) {
        await route.fulfill({ status: 403, json: { detail: "Forbidden" } });
      } else {
        // Simulate a stale manager projection after a failed write.
        await route.continue();
      }
    });
    await page.goto("/tournaments/bracket-manager-smoke/bracket" + (privateBoard ? "?invite_code=BRACKET2026" : ""));
    const first = page.getByTestId("bracket-match").first();
    const controls = page.locator(".grid-manage, .bracket-pencil, .bracket-workline, .series-input, .match-schedule-controls");
    const alert = page.locator(".bracket-error");
    try {
      if (privateBoard) {
        await page.getByTestId("bracket-score-mode").click();
        await first.locator(".bracket-pencil").click();
        await first.getByRole("spinbutton").first().fill("1");
        await first.locator(".bracket-accept").click();
      } else {
        await page.getByTestId("bracket-schedule-mode").click();
        await page.locator(".bracket-round .bracket-pencil").first().click();
        await page.getByLabel("Дата раунда 1").fill("2099-07-26");
        await page.getByLabel("Время раунда 1").fill("18:00");
        await page.locator(".bracket-round .bracket-accept").click();
      }
      await expect.poll(() => reads.length).toBe(1);
      await expect(alert).toContainText("Нет доступа к управлению сеткой");
      await expect(controls).toHaveCount(0);
      await expect(first.locator(".score-value")).toHaveText(["0", "1"]);
      expect(writes).toHaveLength(1);
      expect(new URL(writes[0]).searchParams.has("invite_code")).toBe(false);
      expect(new URL(reads[0]).searchParams.get("invite_code")).toBe(privateBoard ? "BRACKET2026" : null);
    } finally {
      release();
    }
    const open = first.locator(".team-name-label").first();
    await expect(open).toBeEnabled();
    await expect(alert).toContainText("Нет доступа к управлению сеткой");
    await expect(controls).toHaveCount(0);
    await open.click();
    await page.getByRole("button", { name: "К сетке" }).click();
    await expect(open).toBeEnabled();
    await expect(controls).toHaveCount(0);
    expect(writes).toHaveLength(1);
    expect(reads).toHaveLength(1);
  });
}

test("a manual later round conflict explains why the winner cannot be changed", async ({ page }) => {
  const path = "/api/v1/tournaments/bracket-manager-smoke";
  await page.route(`**${path}/matches/*/report?*`, (route) => route.fulfill({
    status: 409,
    json: { detail: "Completed matches in round 1 cannot be reset while round 2 matches already exist. Delete later-round matches first." },
  }));
  await page.goto("/tournaments/bracket-manager-smoke/bracket");
  await page.getByTestId("bracket-score-mode").click();
  const first = page.getByTestId("bracket-match").first();
  await first.locator(".bracket-pencil").click();
  await first.getByRole("spinbutton").first().fill("2");
  await first.locator(".bracket-accept").click();
  await expect(page.locator(".bracket-error")).toContainText("Уже созданы матчи раунда 2");
  await expect(first.getByRole("spinbutton").first()).toHaveValue("2");
});

test("organizer schedule drafts survive conflicts and terminal status removes both editors", async ({ page }) => {
  const slug = "bracket-manager-smoke";
  let revision = 0;
  await page.route(`**/api/v1/tournaments/${slug}/matches/*/schedule?*`, (route) =>
    route.fulfill({ status: revision === 0 ? 409 : 200, json: {} }));
  await page.route(`**/api/v1/tournaments/${slug}/bracket?*`, async (route) => {
    const board = await (await route.fetch()).json();
    board.revision = ++revision;
    board.matches[0].scheduled_at = "2099-07-26T15:00:00.000Z";
    if (revision === 2) board.tournament_status = "completed";
    await route.fulfill({ json: board });
  });
  await page.goto(`/tournaments/${slug}/bracket`);
  const cards = page.getByTestId("bracket-match");
  const second = cards.nth(1);
  await page.getByTestId("bracket-schedule-mode").click();
  await second.locator(".bracket-pencil").click();
  const date = second.locator('input[type="date"]');
  await date.fill("2099-07-28");
  await second.locator('input[type="time"]').fill("19:00");
  await second.locator(".bracket-accept").click();
  await expect(page.locator(".bracket-error")).toBeVisible();
  await expect(date).toHaveValue("2099-07-28");
  await expect(cards.first().locator("time")).toHaveAttribute("datetime", "2099-07-26T15:00:00.000Z");
  await second.locator(".bracket-accept").click();
  await expect(cards.locator("input, .bracket-pencil")).toHaveCount(0);
  await expect(page.getByTestId("bracket-schedule-mode")).toHaveCount(0);
  await expect(page.getByTestId("bracket-score-mode")).toHaveCount(0);
});

test("inline editors apply a round, a match override and intermediate series points", async ({ page }, testInfo) => {
  const path = "/api/v1/tournaments/bracket-manager-smoke";
  const board = await (await page.request.get(`${path}/bracket?teams_view=summary`)).json();
  for (const team of board.teams) team.members = [];
  const stamp = "2099-07-26T15:00:00.000Z";
  const first = board.matches[0];
  let reads = 0;
  await page.route(`**${path}/bracket?*`, async (route) => { reads++; await route.continue(); });
  await page.route(`**${path}/rounds/1/schedule`, async (route) => {
    expect(route.request().method()).toBe("PATCH");
    expect(route.request().postDataJSON()).toEqual({ expected_revision: 0, keep_overrides: true, scheduled_at: stamp });
    board.revision++;
    for (const match of board.matches.slice(0, 2)) {
      Object.assign(match, { scheduled_at: stamp, round_scheduled_at: stamp, schedule_override: false });
    }
    await route.fulfill({ json: board });
  });
  await page.route(`**${path}/matches/${first.id}/schedule?*`, async (route) => {
    const inherit = board.revision === 2;
    expect(route.request().postDataJSON()).toEqual({
      expected_revision: board.revision, scheduled_at: null, ...(inherit ? { inherit_round: true } : {}),
    });
    first.scheduled_at = inherit ? stamp : null;
    first.schedule_override = !inherit;
    board.revision++;
    await route.fulfill({ json: board });
  });
  await page.route(`**${path}/matches/${first.id}/report?*`, async (route) => {
    expect(route.request().postDataJSON()).toEqual({
      expected_revision: 3, series_score: true, home_score: 1, away_score: 1,
    });
    Object.assign(first, {
      status: "live", score_a: 1, home_score: 1, winner_team_id: null, winner_side: null,
    });
    board.revision++;
    await route.fulfill({ json: board });
  });
  await page.goto("/tournaments/bracket-manager-smoke/bracket");
  const cards = page.getByTestId("bracket-match");
  const card = cards.first();
  const schedule = page.getByTestId("bracket-schedule-mode");
  await schedule.click();
  await expect(page.locator(".bracket-workline")).toHaveCount(0);
  await expect(page.locator(".bracket-round .bracket-pencil")).toHaveCount(2);
  await page.locator(".bracket-round .bracket-pencil").first().click();
  await page.getByLabel("Дата раунда 1").fill("2099-07-26");
  await page.getByLabel("Время раунда 1").fill("18:00");
  await page.screenshot({ scale: "css", fullPage: true, path: testInfo.outputPath("inline-round.png") });
  await page.locator(".bracket-round .bracket-accept").click();
  await expect(cards.locator("time")).toHaveCount(2);
  await card.locator(".bracket-pencil").click();
  await page.getByText("Снять время").click();
  await card.locator(".bracket-accept").click();
  await expect(card.locator("time")).toHaveCount(0);
  await card.locator(".bracket-pencil").click();
  await page.getByText("Время раунда", { exact: true }).click();
  await card.locator(".bracket-accept").click();
  await expect(card.locator("time")).toHaveAttribute("datetime", stamp);
  await schedule.click();
  await expect(page.locator(".bracket-pencil")).toHaveCount(0);
  const score = page.getByTestId("bracket-score-mode");
  await score.click();
  await expect(page.locator(".bracket-workline")).toHaveCount(0);
  await card.locator(".bracket-pencil").click();
  await card.getByRole("spinbutton").first().fill("3");
  await expect(card.locator(".bracket-accept")).toBeDisabled();
  await card.getByRole("spinbutton").first().fill("1");
  await expect(page.locator(".bracket-wrap")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ scale: "css", fullPage: true, path: testInfo.outputPath("inline-score.png") });
  await card.locator(".bracket-accept").click();
  await expect(card.locator(".score-value")).toHaveText(["1", "1"]);
  await expect(card.locator(".bracket-pencil")).toBeEnabled();
  await score.click();
  await expect(card.locator(".match-state")).toHaveAttribute("title", "Идёт");
  await card.locator(".team-name-label").first().click();
  await expect(page.locator(".match-heading time")).toHaveAttribute("datetime", stamp);
  await expect(page.locator(".match-heading time")).toContainText("18:00 МСК");
  await expect(page.locator(".match-points")).toContainText("Идёт");
  expect(reads).toBe(0);
});

test("match is read-only and emblems navigate to a searchable roster", async ({ page }, testInfo) => {
  await page.goto("/tournaments/bracket-manager-smoke/bracket");
  const open = page.getByRole("button", { name: "Матч #1", exact: true });
  await expect(open).toBeEnabled();
  await open.press("Enter");
  await expect(page.getByRole("heading", { name: "Матч #1" })).toBeVisible();
  await expect(page.getByTestId("bracket-score-mode")).toHaveCount(0);
  await expect(page.getByTestId("bracket-schedule-mode")).toHaveCount(0);
  const spotlight = page.locator(".bracket-versus");
  await expect(spotlight.getByRole("button")).toHaveCount(2);
  await expect(spotlight).toContainText("Идёт");
  await expect(page.locator(".bracket-detail")).not.toContainText("проходит");
  await page.screenshot({ scale: "css", fullPage: true, path: testInfo.outputPath("inline-match.png") });
  await spotlight.getByRole("button", { name: "Состав команды Aqua Wardens" }).click();
  await expect(page.getByText("Замена", { exact: true })).toBeVisible();
  await expect(page.locator(".roster-gameplay")).toHaveCount(0);
  if (await page.locator(".all-teams").isVisible()) await page.locator(".all-teams").click();
  await page.getByLabel("Название команды").fill("Neon");
  await page.locator(".bracket-team-list button").click();
  await page.locator(".bracket-squad").getByRole("button", { name: /ShadowHawk/ }).click();
  await expect(page.getByText("Карточка игрока недоступна.")).toBeVisible();
  await page.getByRole("button", { name: "К матчу #1" }).click();
  await page.getByRole("button", { name: "К сетке" }).click();
  await expect(page.getByTestId("bracket-score-mode")).toBeVisible();
});

test("authorized player card stays scoped and contains no account email", async ({ page }, testInfo) => {
  await page.context().addCookies([{ name: "deadlock_platform_session", value: "smoke-session", url: "http://127.0.0.1:3100" }]);
  let rosterReads = 0;
  const profiles: string[] = [];
  const roles = [
    ["Semi-Support", "Support", "Carry", "Semi-Carry"], ["Carry", "Semi-Carry"], ["Support"],
    ["Support", "Semi-Carry", "Semi-Support"], ["Semi-Carry"], [], ["Semi-Support", "Support"]
  ];
  const pools = [
    ["Kelvin", "Haze", "Warden", "Ivy"], ["Ivy", "Dynamo", "Viscous"], ["Vindicta", "Seven", "Infernus"],
    ["Haze", "Kelvin", "Lady Geist"], ["Abrams", "Lash", "Ivy"], ["Dynamo"], ["Ivy", "Haze", "Warden"]
  ];
  await page.route("**/night-veil-open-5/bracket?*", async (route) => {
    const query = new URL(route.request().url()).searchParams;
    expect(query.get("teams_view")).toBe("full");
    expect(query.get("team_id")).toBe("2");
    rosterReads++;
    const response = await route.fetch();
    const payload = await response.json();
    for (const [index, member] of payload.teams[0].members.entries()) {
      member.roles = roles[index];
      member.heroes = pools[index];
      member.avatar_url = `/assets/heroes/${pools[index][0]}.png`;
      if (index === 3) Object.assign(member, { handle: "LongPlayerNameWithoutSpaces", rank: "Ascendant", subrank: 6 });
    }
    await route.fulfill({ response, json: payload });
  });
  await page.route("**/night-veil-open-5/profiles/u_shadow", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    payload.deadlock_profile.roles = roles[0];
    await route.fulfill({ response, json: payload });
  });
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/v1/tournaments/night-veil-open-5/profiles/")) profiles.push(path);
  });
  await page.goto("/tournaments/night-veil-open-5/bracket");
  const teamButton = page.getByRole("button", { name: "Состав команды Neon Revenants" });
  await expect(teamButton).toBeEnabled();
  if (testInfo.project.name === "wide-1300") await teamButton.press("Enter");
  else await teamButton.click();
  const squad = page.locator(".bracket-squad");
  const captain = squad.getByRole("button", { name: /ShadowHawk/ });
  const bench = squad.getByRole("button", { name: /Comet/ });
  await expect(captain.locator(".roster-role")).toHaveText(["Carry", "Semi-Carry", "Support", "Semi-Support"]);
  await expect(captain.locator(".roster-gameplay img")).toHaveCount(3);
  await expect(captain).toContainText("Oracle V");
  await expect(bench.locator(".roster-role")).toHaveText(["Support", "Semi-Support"]);
  await expect(bench.getByRole("img", { name: "Ivy" })).toBeVisible();
  await expect(bench).toContainText("Oracle IV");
  const rows = squad.locator("button[aria-expanded]");
  const longRank = rows.nth(3).locator(".roster-rank");
  await expect(longRank).toHaveText("Ascendant VI");
  const rankFits = () => longRank.evaluate((node) => node.scrollWidth <= node.clientWidth + 1);
  expect(await rankFits()).toBe(true);
  const columns = () => rows.evaluateAll((items) => items.map((item) => {
    const row = item.getBoundingClientRect();
    const rank = item.querySelector(".roster-rank")!.getBoundingClientRect();
    const name = item.querySelector(".roster-person")!.getBoundingClientRect();
    return [name.left - row.left, rank.left - row.left, row.height];
  }));
  const closed = await columns();
  expect(closed).toHaveLength(7);
  expect(closed.every(([name, rank, height]) => name === closed[0][0] && rank === closed[0][1] && height === closed[0][2])).toBe(true);
  const cells = await rows.evaluateAll((items) => items.map((item) => {
    const row = item.getBoundingClientRect();
    const slots = Array.from(item.querySelectorAll(".roster-roles > span"), (slot) => {
      const box = slot.getBoundingClientRect();
      return { role: slot.textContent, x: box.left - row.left, y: box.top - row.top };
    });
    const hero = item.querySelector(".roster-heroes img")!.getBoundingClientRect();
    return { slots, hero: [hero.left - row.left, hero.width, hero.height], overflow: item.scrollWidth - item.clientWidth };
  }));
  const [carry, semi, support, secondary] = cells[0].slots;
  expect([support.x, secondary.x, carry.y, support.y]).toEqual([carry.x, semi.x, semi.y, secondary.y]);
  expect(carry.x).toBeLessThan(semi.x);
  expect(carry.y).toBeLessThan(support.y);
  expect(cells[0].hero[1]).toBeCloseTo(cells[0].hero[2], 0);
  for (const [index, cell] of cells.entries()) {
    expect(cell.overflow).toBeLessThanOrEqual(1);
    expect(cell.hero).toEqual(cells[0].hero);
    expect(cell.slots).toEqual(cells[0].slots.map((slot) => ({
      ...slot, role: roles[index].includes(slot.role!) ? slot.role : ""
    })));
  }
  const panel = page.locator(".bracket-team-layout > section");
  await panel.screenshot({ scale: "css", path: testInfo.outputPath("roster-closed.png") });
  expect(rosterReads).toBe(1);
  expect(profiles).toEqual([]);
  if (!testInfo.project.use.hasTouch) {
    if (testInfo.project.name === "wide-1300") await captain.focus();
    else await captain.hover();
    await expect.poll(() => profiles).toEqual(["/api/v1/tournaments/night-veil-open-5/profiles/u_shadow"]);
  }
  await captain.click();
  await expect(page.getByTestId("gameplay-frozen")).toBeVisible();
  expect(profiles).toEqual(["/api/v1/tournaments/night-veil-open-5/profiles/u_shadow"]);
  await expect(page.locator(".roster-player .profile-card")).toBeInViewport({ ratio: 0.8 });
  await expect(page.locator(".roster-player .profile-card")).not.toContainText("@example.test");
  await expect(squad.locator(".profile-card-roles span")).toHaveText(await captain.locator(".roster-role").allTextContents());
  expect(await rankFits()).toBe(true);
  await expect(squad.locator(".roster-gameplay img:visible, .roster-role:visible")).toHaveCount(0);
  const opened = await columns();
  expect(opened.map((row) => row.slice(0, 2))).toEqual(closed.map((row) => row.slice(0, 2)));
  if (await panel.evaluate((node) => node.clientWidth > 550)) expect(opened).toEqual(closed);
  await panel.screenshot({ scale: "css", animations: "disabled", path: testInfo.outputPath("roster-open.png") });
  await page.screenshot({ scale: "css", fullPage: true, path: testInfo.outputPath("inline-player.png") });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.route("**/night-veil-open-5/profiles/u_comet", (route) => route.fulfill({ json: {
    profile: { user_id: "u_comet", display_name: "Comet", show_discord: false, discord_account: "concealed" },
    deadlock_profile: { user_id: "u_comet", rank: "Oracle", subrank: 4, roles: ["Support"], pool: ["Ivy"] }
  } }));
  await page.locator(".bracket-squad").getByRole("button", { name: /Comet/ }).click();
  const reserve = page.locator(".roster-player .profile-card");
  await expect(reserve.locator(".profile-card-name a")).toHaveText("Comet");
  await expect(reserve).toBeInViewport({ ratio: 0.8 });
  await expect(reserve).not.toContainText("concealed");
  await bench.locator(":scope > svg:last-child").click();
  await expect(squad.locator(".roster-player")).toHaveCount(0);
  await expect(bench.locator(".roster-heroes")).toBeVisible();
  expect(await columns()).toEqual(closed);
  expect(rosterReads).toBe(1);
});

test("keyboard selection cancels another row's pending hover without aborting the focused profile", async ({ page }) => {
  await page.context().addCookies([{ name: "deadlock_platform_session", value: "smoke-session", url: "http://127.0.0.1:3100" }]);
  await page.clock.install({ time: new Date("2026-07-20T12:00:00Z") });
  let release!: () => void;
  const delayed = new Promise<void>((resolve) => { release = resolve; });
  const requests: string[] = [];
  await page.route("**/tournaments/night-veil-open-5/profiles/*", async (route) => {
    const id = new URL(route.request().url()).pathname.split("/").pop()!;
    requests.push(id);
    if (id === "u_shadow") await delayed;
    await route.continue();
  });
  await page.goto("/tournaments/night-veil-open-5/bracket");
  await page.getByRole("button", { name: "Состав команды Neon Revenants" }).click();
  const roster = page.locator(".bracket-squad");
  const focused = roster.getByRole("button", { name: /ShadowHawk/ });
  await expect(focused).toBeVisible();
  await page.clock.pauseAt(new Date("2026-07-20T12:01:00Z"));
  try {
    await focused.focus();
    await expect.poll(() => requests).toEqual(["u_shadow"]);
    await roster.getByRole("button", { name: /EchoBlade/ })
      .dispatchEvent("pointermove", { pointerType: "mouse", movementX: 1 });
    await page.keyboard.press("Enter");
    await expect(focused).toHaveAttribute("aria-busy", "true");
    await page.clock.runFor(250);
  } finally {
    release();
  }
  await expect(roster.locator(".profile-card-name a")).toHaveText("ShadowHawk");
  await expect(focused).toHaveAttribute("aria-busy", "false");
  expect(requests).toEqual(["u_shadow"]);
});

test("quick roster changes discard a delayed scoped profile without a loading flash", async ({ page }) => {
  await page.context().addCookies([{ name: "deadlock_platform_session", value: "smoke-session", url: "http://127.0.0.1:3100" }]);
  let release!: () => void;
  const delayed = new Promise<void>((resolve) => { release = resolve; });
  let calls = 0;
  await page.route("**/tournaments/night-veil-open-5/profiles/u_shadow", async (route) => {
    calls++;
    const response = await route.fetch();
    await delayed;
    await route.fulfill({ response });
  });
  await page.goto("/tournaments/night-veil-open-5/bracket");
  await page.getByRole("button", { name: "Состав команды Neon Revenants" }).click();
  const roster = page.locator(".bracket-squad");
  await roster.getByRole("button", { name: /ShadowHawk/ }).click();
  await expect(roster.locator(".roster-player")).toHaveAttribute("aria-busy", "true");
  await expect(roster).not.toContainText("Загрузка");
  await roster.getByRole("button", { name: /EchoBlade/ }).click();
  await expect(roster.locator(".profile-card-name a")).toHaveText("EchoBlade");
  release();
  await expect(roster.locator(".profile-card-stats")).toContainText("Emissary III");
  await expect(roster.locator(".profile-card")).not.toContainText("shadowhawk");
  expect(calls).toBe(1);
});

test("rapid roster switches never expose a removed player while revalidating the first team", async ({ page }) => {
  await page.context().addCookies([{ name: "deadlock_platform_session", value: "smoke-session", url: "http://127.0.0.1:3100" }]);
  await page.goto("/tournaments/night-veil-open-5/bracket");
  await page.getByRole("button", { name: "Состав команды Neon Revenants" }).click();
  const roster = page.locator(".bracket-squad");
  await roster.getByRole("button", { name: /ShadowHawk/ }).click();
  await expect(roster.locator(".profile-card-name a")).toHaveText("ShadowHawk");

  let release!: () => void;
  const delayed = new Promise<void>((resolve) => { release = resolve; });
  const requested: string[] = [];
  await page.route("**/tournaments/night-veil-open-5/bracket?*", async (route) => {
    const id = new URL(route.request().url()).searchParams.get("team_id");
    if (!id) return route.continue();
    const response = await route.fetch();
    const payload = await response.json();
    requested.push(id);
    await delayed;
    if (id === "2") {
      const team = payload.teams.find((item: { id: string }) => item.id === id);
      team.members = team.members.filter((member: { user_id: string }) => member.user_id !== "u_shadow");
    }
    await route.fulfill({ response, json: payload });
  });
  const teams = page.locator(".bracket-team-list");
  const allTeams = page.locator(".all-teams");
  try {
    if (await allTeams.isVisible()) await allTeams.click();
    else await teams.getByRole("button", { name: /Aqua Wardens/ }).click();
    await expect.poll(() => requested).toEqual(["1"]);
    await teams.getByRole("button", { name: /Neon Revenants/ }).click();
    await expect.poll(() => requested).toEqual(["1", "2"]);
    await expect(page.locator(".roster-pending")).toHaveAttribute("aria-busy", "true");
    await expect(roster).toHaveCount(0);
  } finally {
    release();
  }
  await expect(roster.getByRole("button", { name: /EchoBlade/ })).toBeVisible();
  await expect(roster).not.toContainText("ShadowHawk");
  await expect(page.locator(".roster-player")).toHaveCount(0);
});

test("team filtering clears the player card and cannot retain a filtered-out roster", async ({ page }) => {
  await page.context().addCookies([{ name: "deadlock_platform_session", value: "smoke-session", url: "http://127.0.0.1:3100" }]);
  await page.goto("/tournaments/night-veil-open-5/bracket");
  await page.getByRole("button", { name: "Состав команды Neon Revenants" }).click();
  const roster = page.locator(".bracket-squad");
  await roster.getByRole("button", { name: /ShadowHawk/ }).click();
  await expect(page.locator(".roster-player .profile-card-name a")).toHaveText("ShadowHawk");
  const allTeams = page.locator(".all-teams");
  if (await allTeams.isVisible()) await allTeams.click();
  const search = page.getByLabel("Название команды");
  await search.fill("Aqua");
  await expect(page.locator(".roster-player .profile-card")).toHaveCount(0);
  await expect(page.locator(".bracket-team-layout h3")).toHaveText("Aqua Wardens");
  await expect(roster).toContainText("lisalexy");
  await expect(roster).not.toContainText("ShadowHawk");
  await search.fill("NO-MATCH");
  await expect(page.getByText("Ничего не найдено")).toBeVisible();
  await expect(page.locator(".bracket-team-layout h3, .bracket-squad, .roster-player .profile-card")).toHaveCount(0);
  await search.fill("Neon");
  await page.locator(".bracket-team-list button").click();
  await expect(roster).toContainText("ShadowHawk");
  await expect(page.locator(".roster-player .profile-card")).toHaveCount(0);
});

test("match back restores an expanded panned grid and find targets the opened match", async ({ page }) => {
  await page.goto("/tournaments/large-board-smoke/bracket");
  const shell = page.getByTestId("bracket-shell");
  const wrap = page.locator(".bracket-wrap");
  await page.getByRole("button", { name: "Развернуть сетку" }).click();
  await expect(wrap).toHaveAttribute("data-expanded", "true");
  await page.locator(".board-search input").fill("#16");
  await page.locator(".bracket-results button").click();
  await expect(page.locator('[data-highlight="selected"]')).toHaveAttribute("aria-label", "Матч #16");
  const zoom = page.locator(".grid-zoom button").nth(1);
  const start = await zoom.textContent();
  await page.getByRole("button", { name: "Приблизить" }).click();
  await expect(zoom).not.toHaveText(start!);
  const scale = await zoom.textContent();
  const open = page.getByRole("button", { name: "Матч #17", exact: true });
  await expect(open).toBeInViewport();
  await shell.evaluate((el) => el.scrollTo(18, el.scrollTop + 40));
  const position = () => shell.evaluate((el) => [el.scrollLeft, el.scrollTop]);
  const saved = await position();
  expect(saved[0]).toBeGreaterThan(0);
  expect(saved[1]).toBeGreaterThan(0);
  await open.press("Enter");
  await page.getByRole("button", { name: "К сетке" }).click();
  await expect(wrap).toHaveAttribute("data-expanded", "true");
  await expect(zoom).toHaveText(scale!);
  await expect.poll(position).toEqual(saved);
  await expect(open).toBeInViewport();
  await open.press("Enter");
  await page.getByRole("button", { name: "В сетке" }).click();
  await expect(wrap).toHaveAttribute("data-expanded", "true");
  const target = page.locator('[data-highlight="selected"]');
  await expect(target).toHaveAttribute("aria-label", "Матч #17");
  await expect(target).toBeInViewport();
  await expect.poll(() => target.evaluate((card) => {
    const box = card.getBoundingClientRect();
    const area = card.closest(".bracket-shell")!;
    const head = area.querySelector(".bracket-heads")!.getBoundingClientRect();
    return Math.abs(box.top + box.height / 2 - (head.bottom + area.getBoundingClientRect().bottom) / 2);
  })).toBeLessThan(8);
});

test("direct navigation and reload hydrate one server-rendered bracket", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error" && /hydrat|React error #418/i.test(message.text())) errors.push(message.text());
  });
  await page.addInitScript(() => {
    // Include hidden stream segments and replacements before Playwright can
    // interact. The first server node must also be the only interactive one.
    const seen = new Set<Element>();
    new MutationObserver(() => {
      document.querySelectorAll('[data-testid="bracket-shell"]').forEach((shell) => seen.add(shell));
      Reflect.set(window, "bracketShellCount", seen.size);
    }).observe(document, { childList: true, subtree: true });
  });
  for (const visit of ["direct", "reload"]) {
    const response = visit === "direct" ? await page.goto("/tournaments/large-board-smoke/bracket") : await page.reload();
    const html = await response!.text();
    expect(html.match(/data-testid="bracket-shell"/g)).toHaveLength(1);
    await expect(page.getByTestId("bracket-shell")).toBeVisible();
    await expect(page.getByRole("button", { name: "Матч #1", exact: true })).toBeEnabled();
    await expect(page.getByTestId("bracket-match")).toHaveCount(63);
    expect(await page.evaluate(() => Reflect.get(window, "bracketShellCount"))).toBe(1);
    expect(errors).toEqual([]);
  }
});

test("bracket connectors, jumps and mouse panning remain aligned", async ({ page }, testInfo) => {
  await page.goto("/tournaments/large-board-smoke/bracket");
  const shell = page.getByTestId("bracket-shell");
  await expect(shell).toBeVisible();
  await page.getByRole("button", { name: "Вернуться к выбранному матчу" }).click();
  await expect(page.locator('[data-highlight="selected"] .pair-line')).toHaveCount(2);
  await page.screenshot({ scale: "css", fullPage: true, path: testInfo.outputPath("inline-board.png") });
  await page.getByLabel("Перейти к раунду").selectOption("0");
  const difference = await shell.evaluate((root) => {
    const path = root.querySelector<SVGPathElement>(".bracket-lines path")!;
    const frame = root.querySelector<HTMLElement>(".match-frame")!.getBoundingClientRect();
    const start = path.getPointAtLength(0).matrixTransform(path.getScreenCTM()!);
    return Math.hypot(start.y - (frame.top + frame.height / 2), start.x - frame.right);
  });
  expect(difference).toBeLessThan(2);
  await shell.evaluate((node) => node.scrollIntoView({ block: "center" }));
  const box = (await shell.boundingBox())!;
  const before = await shell.evaluate((node) => node.scrollTop);
  await page.mouse.move(box.x + 5, box.y + 250);
  await page.mouse.down();
  await page.mouse.move(box.x + 5, box.y + 140, { steps: 6 });
  await page.mouse.up();
  await expect.poll(() => shell.evaluate((node) => node.scrollTop)).toBeGreaterThan(before);
  await page.getByLabel("Перейти к раунду").selectOption("5");
  await expect(page.locator('[data-highlight="selected"]')).toHaveAttribute("aria-label", "Матч #63");
  await page.getByRole("button", { name: "Развернуть сетку" }).click();
  await expect(page.locator(".bracket-wrap")).toHaveAttribute("data-expanded", "true");
  await page.keyboard.press("Escape");
  await expect(page.locator(".bracket-wrap")).toHaveAttribute("data-expanded", "false");
  await shell.evaluate((node) => node.scrollIntoView({ block: "center" }));
  const zoom = page.locator(".grid-zoom button").nth(1);
  const oldScale = parseInt((await zoom.textContent())!);
  await shell.hover();
  await page.mouse.wheel(0, -120);
  await expect.poll(async () => parseInt((await zoom.textContent())!)).toBeGreaterThan(oldScale);
  await zoom.click();
  const map = page.locator(".map-toggle");
  if (await map.isVisible()) await map.click();
  await page.getByRole("button", { name: "Как смотреть сетку" }).click();
  await expect(page.getByRole("heading", { name: "Как смотреть сетку" })).toBeVisible();
  await page.getByRole("button", { name: "К сетке" }).click();
  await expect(page.locator('[data-highlight="selected"]')).toHaveAttribute("aria-label", "Матч #63");
});

test("an 8192-team bracket renders a bounded viewport and can jump to an offscreen match", async ({ page }) => {
  await page.context().addCookies([{ name: "full-size-bracket", value: "1", url: "http://127.0.0.1:3100" }]);
  await page.goto("/tournaments/large-board-smoke/bracket");
  const selected = page.locator('[data-highlight="selected"]');
  await expect(selected).toHaveAttribute("aria-label", "Матч #8191");
  await expect(selected).toBeInViewport();
  await page.locator(".board-search input").fill("#3032");
  await page.locator(".bracket-results button").click();
  await expect(selected).toHaveAttribute("aria-label", "Матч #3032");
  await expect(selected).toBeInViewport();
  await expect(selected).toBeFocused();
  expect(await page.getByTestId("bracket-match").count()).toBeLessThan(128);
});

test("a 64-team bracket opens from detail and responds to zoom", async ({ page }, testInfo) => {
  const detail = "/tournaments/large-board-smoke";
  await page.goto(detail);
  for (const visit of ["first", "return"]) {
    await expect(page.getByTestId("tournament-detail-lifecycle")).toHaveAttribute("data-settled", "true");
    const link = page.getByRole("tab", { name: "Сетка" });
    await expect(link).toHaveAttribute("href", `${detail}/bracket`);
    await link.evaluate((node) => {
      performance.clearResourceTimings();
      performance.clearMarks("board-click");
      performance.clearMarks("board-frame");
      node.addEventListener("click", () => {
        performance.mark("board-click");
        // Keep Playwright actionability checks and protocol round trips out of the paint estimate.
        function observeBoard() {
          const matches = document.querySelectorAll('[data-testid="bracket-match"]');
          const label = document.querySelector('[data-measured="true"] [data-highlight="selected"] .team-name-label');
          const rect = label?.getBoundingClientRect();
          if (matches.length === 63 && label?.textContent === "Команда 1" && rect
            && label.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2))) {
            requestAnimationFrame(() => performance.mark("board-frame"));
          } else {
            requestAnimationFrame(observeBoard);
          }
        }
        requestAnimationFrame(observeBoard);
      }, { capture: true, once: true });
    });
    await link.click();
    await expect(page).toHaveURL(`${detail}/bracket`);
    await expect(page.getByTestId("bracket-match")).toHaveCount(63);
    await page.waitForFunction(() => performance.getEntriesByName("board-frame").length > 0);
    await expect(page.locator('[data-highlight="selected"]')).toBeInViewport({ ratio: 0.99 });

    const canvas = page.locator(".bracket-canvas");
    const before = await canvas.evaluate((node) => node.getBoundingClientRect().width);
    await page.getByRole("button", { name: "Приблизить" }).click();
    await expect.poll(() => canvas.evaluate((node) => node.getBoundingClientRect().width)).toBeGreaterThan(before);

    const timing = await page.evaluate(() => {
      const start = performance.getEntriesByName("board-click")[0].startTime;
      const frame = performance.getEntriesByName("board-frame")[0].startTime;
      const requests = (performance.getEntriesByType("resource") as PerformanceResourceTiming[])
        .filter((entry) => new URL(entry.name).pathname === location.pathname
          && entry.startTime >= start && entry.responseEnd <= frame);
      const route = requests.at(-1);
      return {
        clickToFrameMs: Math.round(frame - start),
        routeRequests: requests.length,
        clickToFirstByteMs: route ? Math.round(route.responseStart - start) : null,
        clickToResponseEndMs: route ? Math.round(route.responseEnd - start) : null,
        encodedBytes: route?.encodedBodySize ?? null
      };
    });
    console.log("BRACKET_METRIC", JSON.stringify({ project: testInfo.project.name, visit, ...timing }));
    if (visit === "first") {
      await page.getByRole("tab", { name: "Обзор" }).click();
      await expect(page).toHaveURL(detail);
    }
  }
});
