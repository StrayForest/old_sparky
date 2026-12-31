import { expect, test } from "@playwright/test";

function tournament(id: string, name: string, status: string) {
  return {
    id,
    slug: id,
    name,
    description: "Concurrency regression tournament",
    visibility: "public",
    status,
    format_slug: "solo",
    organizer_user_id: "u_test",
    organizer_display_name: "Test Organizer",
    participant_count: 0,
    max_participants: 16,
    teams_count: 8,
    allowed_ranks: ["Initiate"],
    starts_at: "2026-09-01T17:00:00Z"
  };
}

function pagedHeaders(limit = 9) {
  return {
    "X-Limit": String(limit),
    "X-Has-More": "false"
  };
}

test("catalog cards are readable but filters stay disabled until hydration", async ({ page }) => {
  // Allow the inline stream bootstrap to reveal the cards before React loads.
  let releaseScripts!: () => void;
  const scriptsReady = new Promise<void>((resolve) => { releaseScripts = resolve; });
  await page.route((url) => url.pathname.startsWith("/_next/static/") && url.pathname.endsWith(".js"), async (route) => {
    await scriptsReady;
    await route.continue();
  });
  const status = page.getByTestId("status-filter");
  try {
    await page.goto("/tournaments", { waitUntil: "commit" });
    await expect(page.getByTestId("tournament-card").first()).toBeVisible();
    await expect(page.getByTestId("tournament-search-filter")).toBeDisabled();
    await expect(status).toBeDisabled();
    await expect(page.getByTestId("rank-filter")).toBeDisabled();
    await expect(page.getByTestId("tournament-scope-filter")).toBeDisabled();
    await expect(page.getByTestId("date-sort-filter")).toBeDisabled();
    await expect(page.getByRole("button", { name: "Сбросить" })).toBeDisabled();
  } finally {
    releaseScripts();
  }
  await expect(status).toBeEnabled();
});

test("tournament list reuses the server-rendered first page without a duplicate browser fetch", async ({ page }) => {
  const browserTournamentRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (request.method() === "GET" && url.pathname === "/api/v1/tournaments") {
      browserTournamentRequests.push(url.search);
    }
  });

  await page.goto("/tournaments");
  await expect(page.getByTestId("tournament-card").first()).toBeVisible();
  await expect(page.getByTestId("status-filter")).toBeEnabled();

  expect(browserTournamentRequests).toEqual([]);
});

test("tournament filters keep the newest response when an older request finishes later", async ({ page }) => {
  let releaseOpenRequest = () => {};
  const openRelease = new Promise<void>((resolve) => {
    releaseOpenRequest = resolve;
  });
  let markOpenStarted = () => {};
  const openStarted = new Promise<void>((resolve) => {
    markOpenStarted = resolve;
  });

  await page.route("**/api/v1/tournaments?**", async (route) => {
    const url = new URL(route.request().url());
    const status = url.searchParams.get("status");

    if (status === "registration_open") {
      markOpenStarted();
      await openRelease;
      try {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          headers: pagedHeaders(),
          body: JSON.stringify([
            tournament("stale-open", "Stale Open Cup", "registration_open")
          ])
        });
      } catch {
        // Expected when the older browser request is aborted by the newer filter.
      }
      return;
    }

    if (status === "completed") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: pagedHeaders(),
        body: JSON.stringify([
          tournament("fresh-completed", "Fresh Completed Cup", "completed")
        ])
      });
      return;
    }

    await route.fallback();
  });

  await page.goto("/tournaments");
  await page.getByTestId("status-filter").selectOption("registration_open");
  await openStarted;

  await page.getByTestId("status-filter").selectOption("completed");
  await expect(page.getByRole("heading", { name: "Fresh Completed Cup" })).toBeVisible();

  releaseOpenRequest();

  await expect(page.getByRole("heading", { name: "Fresh Completed Cup" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Stale Open Cup" })).toHaveCount(0);
});

test("public tournament filter pages are cached when the user returns to a query", async ({ page }) => {
  let openRequests = 0;
  await page.route("**/api/v1/tournaments?**", async (route) => {
    const status = new URL(route.request().url()).searchParams.get("status");
    if (status === "registration_open") {
      openRequests += 1;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: pagedHeaders(),
        body: JSON.stringify([tournament("cached-open", "Cached Open Cup", "registration_open")])
      });
      return;
    }
    if (status === "completed") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: pagedHeaders(),
        body: JSON.stringify([tournament("cached-completed", "Cached Completed Cup", "completed")])
      });
      return;
    }
    await route.fallback();
  });

  await page.goto("/tournaments");
  await page.getByTestId("status-filter").selectOption("registration_open");
  await expect(page.getByRole("heading", { name: "Cached Open Cup" })).toBeVisible();
  await page.getByTestId("status-filter").selectOption("completed");
  await expect(page.getByRole("heading", { name: "Cached Completed Cup" })).toBeVisible();
  await page.getByTestId("status-filter").selectOption("registration_open");
  await expect(page.getByRole("heading", { name: "Cached Open Cup" })).toBeVisible();

  expect(openRequests).toBe(1);
});

test("sorting cannot page with the previous cursor when the loading grid collapses", async ({ page }) => {
  const requests: string[] = [];
  // Force the intersection between selecting a new sort and receiving its first page.
  await page.addInitScript(() => {
    window.IntersectionObserver = class extends IntersectionObserver {
      constructor(private readonly callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        super(callback, options);
      }
      override observe(target: Element) {
        if (target.matches(".tournaments-load-sentinel") && document.querySelector(".date-sort-button.active")) {
          this.callback([{ target, isIntersecting: true } as IntersectionObserverEntry], this);
        } else {
          super.observe(target);
        }
      }
    };
  });
  await page.route("**/api/v1/tournaments?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("date_sort")) {
      requests.push(params.get("cursor") ?? "first");
      await route.fulfill({
        headers: pagedHeaders(),
        json: [tournament("nearest", "Nearest Cup", "registration_open")]
      });
      return;
    }
    await route.fulfill({
      headers: { ...pagedHeaders(), "X-Has-More": "true", "X-Next-Cursor": "previous-order" },
      json: Array.from({ length: 9 }, (_, i) => tournament(`cup-${i}`, `Open Cup ${i}`, "registration_open"))
    });
  });
  await page.goto("/tournaments");
  await page.getByTestId("status-filter").selectOption("registration_open");
  await expect(page.getByTestId("tournament-card")).toHaveCount(9);
  await page.getByTestId("date-sort-filter").click();
  await expect(page.getByRole("heading", { name: "Nearest Cup" })).toBeVisible();
  expect(requests).toEqual(["first"]);
});

test("a rejected public page reports one error and leaves the next filter usable", async ({ page }) => {
  const errors: Error[] = [];
  page.on("pageerror", (error) => errors.push(error));
  await page.route("**/api/v1/tournaments?**", async (route) => {
    const status = new URL(route.request().url()).searchParams.get("status");
    await route.fulfill(status === "completed"
      ? { status: 422, json: { detail: "Invalid tournament cursor." } }
      : { headers: pagedHeaders(), json: [tournament("open", "Recovered Cup", "registration_open")] });
  });
  await page.goto("/tournaments");
  await page.getByTestId("status-filter").selectOption("completed");
  await expect(page.getByTestId("tournaments-grid").getByRole("alert")).toBeVisible();
  await page.getByTestId("status-filter").selectOption("registration_open");
  await expect(page.getByRole("heading", { name: "Recovered Cup" })).toBeVisible();
  expect(errors).toEqual([]);
});

test("offscreen countdowns catch up when scrolled into view and expire on time", async ({ page }) => {
  const start = Date.parse("2030-01-01T10:00:00Z");
  await page.clock.install({ time: new Date(start) });
  await page.route("**/api/v1/tournaments?**", async (route) => {
    const offset = Number(new URL(route.request().url()).searchParams.get("cursor"));
    await route.fulfill({
      headers: offset ? pagedHeaders() : { ...pagedHeaders(), "X-Has-More": "true", "X-Next-Cursor": "9" },
      json: Array.from({ length: 9 }, (_, i) => ({
        ...tournament(`cup-${offset + i}`, `Clock Cup ${offset + i}`, "registration_open"),
        registration_closes_at: new Date(start + 60_000).toISOString(),
        starts_at: new Date(start + 120_000).toISOString()
      }))
    });
  });
  await page.goto("/tournaments");
  await page.getByTestId("status-filter").selectOption("registration_open");
  const cards = page.getByTestId("tournament-card");
  await expect(cards).toHaveCount(9);
  const first = cards.first().locator(".tk-timers > :first-child");
  await expect(first).toHaveText(/Рег\. открыта 00:00:\d{2}/);
  await page.getByTestId("tournaments-load-sentinel").scrollIntoViewIfNeeded();
  await expect(cards).toHaveCount(18);
  await cards.last().scrollIntoViewIfNeeded();
  await expect(cards.last()).toBeInViewport();
  await page.clock.fastForward(65_000);
  await expect(cards.last().locator(".tk-timers > :first-child")).toHaveText("Рег. закрыта");
  await expect(first).toContainText("Рег. открыта");
  await first.scrollIntoViewIfNeeded();
  await expect(first).toHaveText("Рег. закрыта");
  await page.clock.fastForward(60_000);
  await expect(cards.first().locator(".tk-timers > :last-child")).toHaveText("Турнир начался");
});
