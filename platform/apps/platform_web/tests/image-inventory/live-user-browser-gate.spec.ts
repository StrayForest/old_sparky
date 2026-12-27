import { expect, test, type Request } from "@playwright/test";
import { setTimeout as delay } from "node:timers/promises";
import {
  LIVE_USER_PAGE_ACTION_TIMEOUT_MS,
  createLiveUserBrowserGateCapture,
  installLiveUserBrowserGate,
  liveUserBrowserGateAttachment,
  navigatePageAfterPendingPostFetches,
} from "../support/live-user-browser-gate";

const origin = "http://image-inventory.test";
const privateCanary = "private-canary-token-7f94";
const externalOrigin = "https://fundingchoicesmessages.google.com";

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((complete) => {
    resolve = complete;
  });
  return { promise, resolve };
}

test("the shared UserQA observer records closed local browser evidence", async ({ browser }) => {
  const context = await browser.newContext();
  const capture = createLiveUserBrowserGateCapture();
  await installLiveUserBrowserGate(context, "local-fixture", origin, capture, new Set(), "player");
  await context.route(`${externalOrigin}/**`, (route) => route.abort("failed"));
  await context.route(`${origin}/**`, async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/") {
      await route.fulfill({
        status: 200,
        contentType: "text/html",
        headers: {
          "content-security-policy": `default-src 'self'; script-src 'self' 'nonce-test'; img-src 'none'; connect-src 'self' ${externalOrigin}`,
        },
        body: [
          `<img src="/private-image?token=${privateCanary}">`,
          `<script nonce="test">void fetch('/auth/login?token=${privateCanary}'); void fetch('/private-request?token=${privateCanary}').catch(() => {}); void fetch('${externalOrigin}/v1/telemetry?token=${privateCanary}', { method: 'POST', body: '${privateCanary}' }).catch(() => {});</script>`,
          '<script src="/throw.js"></script>',
          '<script>window.inlineCanary = "private inline text";</script>',
        ].join(""),
      });
      return;
    }
    if (url.pathname === "/auth/login") {
      await route.fulfill({ status: 403, body: "private auth response" });
      return;
    }
    if (url.pathname === "/throw.js") {
      await route.fulfill({
        status: 200,
        contentType: "application/javascript",
        body: `throw new Error("${privateCanary}");`,
      });
      return;
    }
    await route.abort("failed");
  });

  try {
    const page = await context.newPage();
    capture.checkpoint = "profile";
    await page.goto(`${origin}/`);
    await expect.poll(() => capture.counts.csp_violation).toBeGreaterThan(0);
    await expect.poll(() => capture.counts.csp_console).toBeGreaterThan(0);
    await expect.poll(() => capture.counts.forbidden_request).toBeGreaterThan(0);
    await expect.poll(() => capture.counts.page_error).toBeGreaterThan(0);
    await expect.poll(() => capture.counts.request_failed).toBeGreaterThan(0);

    capture.phase = "logout";
    await page.evaluate(async (token) => {
      await fetch(`/private-request?token=${token}`).catch(() => undefined);
    }, privateCanary);
    await page.evaluate(async (token) => {
      await Promise.all(Array.from({ length: 260 }, (_, index) => (
        fetch(`/private-request?token=${token}-${index}`).catch(() => undefined)
      )));
    }, privateCanary);
    await expect.poll(() => capture.events_truncated).toBe(true);
    await expect.poll(() => capture.counts_truncated).toBe(true);
    expect(capture.counts.request_failed).toBe(255);

    const attachment = liveUserBrowserGateAttachment(capture);
    expect(attachment.schema).toBe(3);
    expect(attachment.coverage).toBe("journey_logout_before_context_close");
    expect(attachment.counts).toEqual({
      csp_violation: expect.any(Number),
      csp_console: expect.any(Number),
      forbidden_request: expect.any(Number),
      page_error: expect.any(Number),
      request_failed: expect.any(Number),
    });
    expect(attachment.events).toHaveLength(32);
    expect(attachment.events.some((event) => event.phase === "journey")).toBe(true);
    expect(attachment.events.some((event) => event.phase === "logout")).toBe(true);
    expect(attachment.events).toContainEqual(expect.objectContaining({
      kind: "request_failed",
      method: "POST",
      resource_type: "fetch",
      route: "external",
      failure_class: "other",
      origin_family: "google_fundingchoices",
      context_role: "player",
      checkpoint: "profile",
    }));
    const serialized = JSON.stringify(attachment);
    expect(serialized).not.toContain(privateCanary);
    expect(serialized).not.toContain("private inline text");
    expect(serialized).not.toContain("private auth response");
    expect(serialized).not.toContain("/private-request");
    expect(serialized).not.toContain("/auth/login");
    expect(serialized).not.toContain(externalOrigin);
    expect(serialized).not.toContain("/v1/telemetry");
  } finally {
    await context.close();
  }
});

test("a same-context fresh read page shares authentication and the strict gate", async ({ browser }) => {
  const context = await browser.newContext();
  const capture = createLiveUserBrowserGateCapture();
  const fixtureExternalOrigin = "https://telemetry.fixture.test";
  await installLiveUserBrowserGate(context, "local-fresh-read", origin, capture, new Set(), "player");
  await context.addCookies([{
    name: "session-fixture",
    value: "same-context-session",
    url: origin,
    httpOnly: true,
    secure: false,
    sameSite: "Lax",
  }]);
  await context.route(`${fixtureExternalOrigin}/**`, (route) => route.abort("failed"));
  await context.route(`${origin}/**`, (route) => route.fulfill({
    status: 200,
    contentType: "text/html",
    body: "<!doctype html><html><body>fresh persisted read</body></html>",
  }));

  try {
    const sourcePage = await context.newPage();
    await sourcePage.goto(`${origin}/`);
    const freshReadPage = await context.newPage();
    expect(freshReadPage.context()).toBe(context);
    expect(await context.cookies(origin)).toContainEqual(expect.objectContaining({
      name: "session-fixture",
      value: "same-context-session",
    }));
    await freshReadPage.goto(`${origin}/`);
    capture.checkpoint = "ready_check";
    await freshReadPage.evaluate((url) => {
      void fetch(url, { method: "POST", body: "local fixture" }).catch(() => undefined);
    }, `${fixtureExternalOrigin}/failed-post`);

    await expect.poll(() => capture.counts.request_failed).toBe(1);
    expect(capture.events).toContainEqual(expect.objectContaining({
      kind: "request_failed",
      method: "POST",
      resource_type: "fetch",
      route: "external",
      origin_family: "other_external",
      context_role: "player",
      checkpoint: "ready_check",
    }));
    expect(capture.failures).toEqual(["local-fresh-read:request_failed"]);
    expect(sourcePage.isClosed()).toBe(false);
  } finally {
    await context.close();
  }
});

test("document navigation waits for pending POST fetches and keeps failures visible", async ({ browser }) => {
  const context = await browser.newContext();
  const capture = createLiveUserBrowserGateCapture();
  const fixtureExternalOrigin = "https://telemetry.fixture.test";
  const postStarted = deferred();
  const postRelease = deferred();
  const latePostStarted = deferred();
  const latePostRelease = deferred();
  const lateAfterEmptySnapshotStarted = deferred();
  const lateAfterEmptySnapshotRelease = deferred();
  let lateAfterEmptySnapshotRouteStarted = false;
  const pollStarted = deferred();
  const pollRelease = deferred();
  const pollFinished = deferred();
  await installLiveUserBrowserGate(context, "local-fixture", origin, capture, new Set(), "player");
  await context.route(`${fixtureExternalOrigin}/pending-post`, async (route) => {
    postStarted.resolve();
    await postRelease.promise;
    await route.fulfill({
      status: 200,
      headers: { "access-control-allow-origin": origin },
      body: "ok",
    });
  });
  await context.route(`${fixtureExternalOrigin}/late-post`, async (route) => {
    latePostStarted.resolve();
    await latePostRelease.promise;
    await route.fulfill({
      status: 200,
      headers: { "access-control-allow-origin": origin },
      body: "ok",
    });
  });
  await context.route(`${fixtureExternalOrigin}/late-after-empty-snapshot`, async (route) => {
    lateAfterEmptySnapshotRouteStarted = true;
    lateAfterEmptySnapshotStarted.resolve();
    await lateAfterEmptySnapshotRelease.promise;
    await route.fulfill({
      status: 200,
      headers: { "access-control-allow-origin": origin },
      body: "ok",
    });
  });
  await context.route(`${fixtureExternalOrigin}/background-poll`, async (route) => {
    pollStarted.resolve();
    await pollRelease.promise;
    await route.fulfill({
      status: 200,
      headers: { "access-control-allow-origin": origin },
      body: "ok",
    });
    pollFinished.resolve();
  });
  await context.route(`${fixtureExternalOrigin}/failed-post`, (route) => route.abort("failed"));
  await context.route(`${origin}/**`, (route) => route.fulfill({
    status: 200,
    contentType: "text/html",
    body: "<!doctype html><html><body>local readiness fixture</body></html>",
  }));

  try {
    const page = await context.newPage();
    const pollingPage = await context.newPage();
    capture.checkpoint = "ready_check";
    await page.goto(`${origin}/`);
    await pollingPage.goto(`${origin}/`);
    await page.evaluate((url) => {
      void fetch(url, { method: "POST", body: "pending" }).catch(() => undefined);
    }, `${fixtureExternalOrigin}/pending-post`);
    await pollingPage.evaluate((url) => {
      void fetch(url).catch(() => undefined);
    }, `${fixtureExternalOrigin}/background-poll`);
    await Promise.all([postStarted.promise, pollStarted.promise]);

    const firstPostFinished = page.waitForEvent("requestfinished", (request) => (
      request.url() === `${fixtureExternalOrigin}/pending-post`
    ));
    let navigationStarted = false;
    const navigation = navigatePageAfterPendingPostFetches(page, (timeout) => {
      navigationStarted = true;
      return page.reload({ timeout });
    });
    await page.evaluate((url) => {
      void fetch(url, { method: "POST", body: "late" }).catch(() => undefined);
    }, `${fixtureExternalOrigin}/late-post`);
    await latePostStarted.promise;
    postRelease.resolve();
    await firstPostFinished;
    await Promise.resolve();
    expect(navigationStarted).toBe(false);
    latePostRelease.resolve();
    await navigation;
    expect(capture.counts.request_failed).toBe(0);

    // The readiness snapshot is page-local and ignores unrelated GET polling.
    pollRelease.resolve();
    await pollFinished.promise;

    // Queue a browser task before readiness begins; the first pending snapshot
    // is empty, but the following task starts a POST fetch before reload.
    const scheduleLateRequest = page.evaluate((url) => {
      const channel = new MessageChannel();
      channel.port1.onmessage = () => {
        channel.port1.close();
        channel.port2.close();
        void fetch(url, { method: "POST", body: "late-empty-snapshot" }).catch(() => undefined);
      };
      channel.port2.postMessage(null);
    }, `${fixtureExternalOrigin}/late-after-empty-snapshot`);
    let lateNavigationStarted = false;
    const lateNavigation = navigatePageAfterPendingPostFetches(page, (timeout) => {
      lateNavigationStarted = true;
      return page.reload({ timeout });
    });
    await expect.poll(() => lateAfterEmptySnapshotRouteStarted).toBe(true);
    await scheduleLateRequest;
    await lateAfterEmptySnapshotStarted.promise;
    expect(lateNavigationStarted).toBe(false);
    lateAfterEmptySnapshotRelease.resolve();
    await lateNavigation;

    await page.evaluate((url) => {
      void fetch(url, { method: "POST", body: "failed" }).catch(() => undefined);
    }, `${fixtureExternalOrigin}/failed-post`);
    await expect.poll(() => capture.counts.request_failed).toBe(1);
    await navigatePageAfterPendingPostFetches(page, (timeout) => page.reload({ timeout }));
    expect(capture.counts.request_failed).toBe(1);
    expect(capture.events).toContainEqual(expect.objectContaining({
      kind: "request_failed",
      method: "POST",
      resource_type: "fetch",
      route: "external",
      origin_family: "other_external",
      context_role: "player",
      checkpoint: "ready_check",
    }));
  } finally {
    postRelease.resolve();
    latePostRelease.resolve();
    lateAfterEmptySnapshotRelease.resolve();
    pollRelease.resolve();
    await context.close();
  }
});

for (const outcome of ["finished", "failed"] as const) {
  test(`bracket reload waits for a delayed ${outcome} POST after the clock advances`, async ({ browser }) => {
    const context = await browser.newContext();
    const capture = createLiveUserBrowserGateCapture();
    const endpoint = "https://pagead2.googlesyndication.com/fixture";
    await installLiveUserBrowserGate(context, "local-bracket", origin, capture, new Set(), "player");
    capture.checkpoint = "bracket";
    const started = deferred();
    await context.route("**/*", async (route) => {
      const request = route.request();
      if (request.url() === endpoint && request.method() === "POST") {
        started.resolve();
        await delay(100);
        if (outcome === "failed") return route.abort("aborted");
        return route.fulfill({ status: 200, headers: { "access-control-allow-origin": origin }, body: "ok" });
      }
      if (request.url() === `${origin}/`) {
        return route.fulfill({ contentType: "text/html", body: '<a href="#bracket">Bracket</a>' });
      }
      return route.abort();
    });

    try {
      const page = await context.newPage();
      await page.goto(`${origin}/`);
      await page.clock.install();
      await navigatePageAfterPendingPostFetches(page, (timeout) => (
        page.getByRole("link", { name: "Bracket" }).click({ timeout })
      ));
      await page.clock.runFor(2_000);
      let settledAt = 0;
      const markSettled = (request: Request) => {
        if (request.url() === endpoint) settledAt = performance.now();
      };
      if (outcome === "finished") page.on("requestfinished", markSettled);
      else page.on("requestfailed", markSettled);
      // Real dispatch can lag behind browser tasks even after runFor completes.
      const post = delay(75).then(() => page.evaluate((url) => {
        void fetch(url, { method: "POST", body: "fixture" }).catch(() => undefined);
      }, endpoint));
      const reload = navigatePageAfterPendingPostFetches(page, async (timeout) => {
        const quietMs = settledAt ? performance.now() - settledAt : 0;
        // Model a POST starting between the readiness decision and document departure.
        await started.promise;
        await page.reload({ timeout });
        return { quietMs, timeout };
      });
      const [, decision] = await Promise.all([post, reload]);
      expect(capture.events).toEqual(outcome === "finished" ? [] : [expect.objectContaining({
        kind: "request_failed", method: "POST", resource_type: "fetch", origin_family: "google_ads",
        context_role: "player", checkpoint: "bracket",
      })]);
      expect(capture.failures).toEqual(outcome === "finished" ? [] : ["local-bracket:request_failed"]);
      expect(decision.quietMs).toBeGreaterThanOrEqual(450);
      expect(decision.timeout).toBeGreaterThan(0);
      expect(decision.timeout).toBeLessThan(LIVE_USER_PAGE_ACTION_TIMEOUT_MS - 500);
    } finally {
      await context.close();
    }
  });
}
