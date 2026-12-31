import { expect, test, type Page } from "@playwright/test";

const sessionCookie = {
  name: "deadlock_platform_session",
  value: "ready-check-timer-session",
  url: "http://127.0.0.1:3100",
};

function isReadyCheckRequest(pathname: string) {
  return pathname.endsWith("/deadlock/ready-check")
    || pathname.endsWith("/deadlock/ready-check/vote");
}

async function preparePage(page: Page, time: string, mode: string) {
  await page.clock.install({ time: new Date(time) });
  // Capture the scheduled boundary so time spent hydrating and selecting the
  // stage does not count twice when advancing the browser clock.
  await page.addInitScript(() => {
    window.setTimeout = new Proxy(window.setTimeout, {
      apply(target, context, args) {
        if (args[1] > 59_000 && args[1] <= 60_000) {
          document.documentElement.dataset.voteBoundary = String(Date.now() + args[1]);
        }
        return Reflect.apply(target, context, args);
      }
    });
  });
  await page.context().addCookies([
    sessionCookie,
    { name: "teams-pending-smoke", value: "1", url: sessionCookie.url },
    {
      name: mode,
      value: "1",
      url: "http://127.0.0.1:3100",
    },
  ]);
}

function trackReadyCheckRequests(page: Page) {
  const requests: string[] = [];
  page.on("request", (request) => {
    if (isReadyCheckRequest(new URL(request.url()).pathname)) {
      requests.push(request.url());
    }
  });
  return requests;
}

function readyButton(page: Page) {
  return page.getByRole("main").getByRole("button", { name: "Подтвердить участие" });
}

async function pauseBeforeVoteBoundary(page: Page) {
  const deadline = await page.locator("html").getAttribute("data-vote-boundary");
  expect(deadline).not.toBeNull();
  await page.clock.pauseAt(new Date(Number(deadline) - 1000));
}

async function waitForReadyCheckTimer(page: Page, phase: string) {
  const step = page.getByTestId("ready-check-step");
  await expect(step).toHaveAttribute("data-ready-check-timer-mounted", "true");
  await expect(step).toHaveAttribute("data-ready-check-phase", phase);
  await page.getByTestId("stage-1").click();
}

test("distant Ready Check uses bounded timers and rechecks at the next boundary", async ({ page }) => {
  await preparePage(page, "2026-05-07T15:30:00Z", "ready-check-timer-distant-smoke");
  await page.addInitScript(() => {
    window.setTimeout = new Proxy(window.setTimeout, {
      apply(target, context, args) {
        if (args[1] > 86_400_000) document.documentElement.dataset.longDelay = String(args[1]);
        return Reflect.apply(target, context, args);
      }
    });
  });
  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "waiting");
  await expect(page.locator("html")).toHaveAttribute("data-long-delay", "2147483647");
  await page.clock.fastForward(2_147_483_647);
  await waitForReadyCheckTimer(page, "waiting");
  await page.clock.fastForward(31 * 86_400_000 - 2_147_483_647);
  await waitForReadyCheckTimer(page, "active");
  await expect(readyButton(page)).toBeEnabled();
});

test("waits before starts_at and activates locally at starts_at without a request", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:29:00Z", "ready-check-timer-before-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "waiting");
  await expect(readyButton(page)).toBeDisabled();
  expect(requests).toHaveLength(0);

  await page.clock.runFor(60_000);
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("crosses the exact starts_at boundary locally", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:29:00Z", "ready-check-timer-at-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "waiting");
  await expect(readyButton(page)).toBeDisabled();
  await pauseBeforeVoteBoundary(page);
  await expect(readyButton(page)).toBeDisabled();
  await page.clock.runFor(1_000);
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("loads after starts_at with an active button and no Ready Check request", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:30:20Z", "ready-check-timer-after-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "active");
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("keeps the initial active state when the optional live state is missing", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:30:20Z", "ready-check-timer-missing-state-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "active");
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("expires locally at ends_at without a request", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:59:00Z", "ready-check-timer-end-boundary-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "active");
  await expect(readyButton(page)).toBeEnabled();
  await pauseBeforeVoteBoundary(page);
  await expect(readyButton(page)).toBeEnabled();
  await page.clock.runFor(1_000);
  await page.getByTestId("stage-1").click();
  await expect(page.getByRole("main").getByRole("button", { name: "Подтверждение закрыто" })).toBeDisabled();
  expect(requests).toHaveLength(0);
});

test("loads after ends_at as expired without a request", async ({ page }) => {
  await preparePage(page, "2026-06-07T16:00:00Z", "ready-check-timer-expired-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "finished");
  await expect(page.getByRole("main").getByRole("button", { name: "Подтверждение закрыто" })).toBeDisabled();
  expect(requests).toHaveLength(0);
});

test("recomputes on visibility restore without an HTTP probe", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:29:00Z", "ready-check-timer-before-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "waiting");
  await expect(readyButton(page)).toBeDisabled();
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "hidden",
    });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.runFor(60_000);
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      value: "visible",
    });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("uses the server-relative monotonic timeline after a wall-clock change", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:29:00Z", "ready-check-timer-before-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "waiting");
  await expect(readyButton(page)).toBeDisabled();
  await page.evaluate(() => {
    const originalDateNow = Date.now;
    Date.now = () => originalDateNow() + 24 * 60 * 60 * 1000;
  });
  await page.clock.runFor(60_000);
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("reloads with a fresh server timestamp before and after the window", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:29:00Z", "ready-check-timer-before-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/tournaments/night-veil-open-5");
  await waitForReadyCheckTimer(page, "waiting");
  await expect(readyButton(page)).toBeDisabled();
  await page.context().clearCookies({ name: "ready-check-timer-before-smoke" });
  await page.context().addCookies([
    {
      name: "ready-check-timer-after-smoke",
      value: "1",
      url: "http://127.0.0.1:3100",
    },
  ]);
  await page.reload();
  await expect(readyButton(page)).toBeEnabled();
  expect(requests).toHaveLength(0);
});

test("does not create Ready Check traffic on unrelated pages", async ({ page }) => {
  await preparePage(page, "2026-06-07T15:29:00Z", "ready-check-timer-before-smoke");
  const requests = trackReadyCheckRequests(page);

  await page.goto("/profile/me");
  await page.goto("/");
  await page.goto("/tournaments/citadel-clash-3");
  expect(requests).toHaveLength(0);
});
