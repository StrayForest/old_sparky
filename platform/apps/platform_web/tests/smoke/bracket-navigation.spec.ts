import { expect, test } from "@playwright/test";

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
