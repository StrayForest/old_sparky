import { expect, test } from "@playwright/test";

test.describe("server-rendered manager bracket", () => {
  test.use({ javaScriptEnabled: false });

  test("score and schedule controls stay disabled until hydration", async ({ page }) => {
    await page.goto("/tournaments/bracket-manager-smoke/bracket");
    const cards = page.getByTestId("bracket-match");
    await expect(cards).toHaveCount(3);
    await expect(cards.locator("input")).toHaveCount(12);
    await expect(cards.locator("input:enabled, button:enabled")).toHaveCount(0);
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
  const submit = (index: number) => cards.nth(index).locator(".match-score-controls button").click();
  for (const index of [0, 1]) {
    await cards.nth(index).getByRole("spinbutton").first().fill(index === 1 ? "1" : "2");
    await cards.nth(index).getByRole("spinbutton").last().fill(index === 1 ? "2" : "0");
  }
  await submit(0);
  await expect(page.locator(".bracket-error")).toBeVisible();
  await expect(cards.first().getByRole("spinbutton").first()).toHaveValue("2");
  await submit(0);
  await expect(cards.last().locator(".team-name-label").first()).toHaveText("Aqua Wardens");
  await expect(cards.nth(1).getByRole("spinbutton").first()).toHaveValue("1");
  await expect(cards.nth(1).getByRole("spinbutton").last()).toHaveValue("2");
  expect(validators).toEqual([null]);
  await submit(1);
  await expect(cards.last().getByRole("spinbutton").first()).toBeEnabled();
  await expect(cards.last().locator(".team-name-label")).toHaveText(["Aqua Wardens", "Neon Revenants"]);
  expect(validators).toEqual([null, null]); // No validator from the pre-score graph.
  await cards.last().getByRole("spinbutton").first().fill("2");
  await cards.last().getByRole("spinbutton").last().fill("0");
  await submit(2);
  await expect(cards.last().locator(".score-value")).toHaveText(["2", "0"]);
  await expect(cards.locator("input, button")).toHaveCount(0);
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
  await first.getByRole("spinbutton").first().fill("2");
  const submit = first.locator(".match-score-controls button");
  await submit.click();
  await expect(submit).toBeEnabled();
  await submit.click();
  await expect(page.locator(".bracket-error")).toBeVisible();
  await expect(submit).toBeEnabled();
  expect(revisions).toEqual([0, 2]);
  expect(reads).toBe(2);
});

test("organizer drafts survive a board refresh and terminal status removes both editors", async ({ page }) => {
  const slug = "bracket-manager-smoke";
  await page.context().addCookies([{ name: slug, value: "1", url: "http://127.0.0.1:3100" }]);
  await page.route(`**/api/v1/tournaments/${slug}/matches/*/schedule`, (route) => route.fulfill({ json: {} }));
  let revision = 0;
  await page.route(`**/api/v1/tournaments/${slug}/bracket?*`, async (route) => {
    const board = await (await route.fetch()).json();
    board.revision = ++revision;
    board.matches[0].scheduled_at = "2099-07-26T15:00:00.000Z";
    board.matches[1].scheduled_at = "2099-07-27T15:00:00.000Z";
    // Even stale organizer capabilities must not keep editors on a terminal board.
    if (revision === 2) board.tournament_status = "completed";
    await route.fulfill({ json: board });
  });
  await page.goto(`/tournaments/${slug}/bracket`);
  const cards = page.getByTestId("bracket-match");
  const first = cards.first();
  const second = cards.nth(1);
  const home = second.getByRole("spinbutton").first();
  const date = second.locator('input[type="date"]');
  await home.fill("2");
  await date.fill("2099-07-28");
  await second.locator('input[type="time"]').fill("19:00");
  await first.locator('input[type="date"]').fill("2099-07-26");
  await first.locator('input[type="time"]').fill("18:00");
  await first.locator(".match-schedule-controls button").click();
  await expect(first.locator(".match-schedule-controls button")).toBeDisabled();
  await expect(home).toBeEnabled();
  await expect(home).toHaveValue("2");
  await expect(date).toHaveValue("2099-07-28");
  await second.locator(".match-schedule-controls button").click();
  await expect(first.locator("time")).toHaveAttribute("datetime", "2099-07-26T15:00:00.000Z");
  await expect(cards.locator("input, button")).toHaveCount(0);
});

test("a 64-team bracket opens from detail and responds to zoom", async ({ page }, testInfo) => {
  const detail = "/tournaments/large-board-smoke";
  await page.goto(detail);
  for (const visit of ["first", "return"]) {
    await expect(page.getByTestId("tournament-detail-lifecycle")).toHaveAttribute("data-settled", "true");
    const link = page.locator(".bracket-open-link");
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
          const label = matches[0]?.querySelector(".team-name-label");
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

    const canvas = page.locator(".bracket-canvas");
    const before = await canvas.evaluate((node) => node.getBoundingClientRect().width);
    await page.locator(".floating-zoom-button").first().click();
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
      await page.locator(".tournament-profile-back").click();
      await expect(page).toHaveURL(detail);
    }
  }
});
