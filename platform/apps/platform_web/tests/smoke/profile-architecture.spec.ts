import { readFile } from "node:fs/promises";
import path from "node:path";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import {
  captainPreferenceFromApi,
  mapProfileWorkspacePayload,
  parseProfileTab,
} from "../../lib/profile-model";
import { assertPublicProfileShell } from "../support/live-image-inventory";

type DreamSlotPayload = {
  slot_number: number;
  allowed_roles: string[];
  desired_heroes: string[];
};

type CaptainPayload = {
  captain_team_name: string;
  slots: DreamSlotPayload[];
};

async function authenticateTestUser(
  page: Page,
  extraCookies: Array<{ name: string; value: string }> = []
) {
  await page.context().addCookies([
    {
      name: "deadlock_platform_session",
      value: "smoke-session",
      url: "http://127.0.0.1:3100",
    },
    ...extraCookies.map((cookie) => ({
      ...cookie,
      url: "http://127.0.0.1:3100",
    })),
  ]);
}

test("profile workspace model preserves captain priority and normalizes six dream slots", ({}, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Pure profile model contract runs once on desktop.");
  const workspace = mapProfileWorkspacePayload({
    profile: {
      user_id: "u_profile",
      account_email: "profile@example.test",
      display_name: "Profile",
      handle: "profile",
      avatar_url: null,
      banner_url: null,
      avatar_media: null,
      banner_media: null,
      bio: null,
      contact_email: "profile@example.test",
      region: "EU",
      steam_id: null,
      discord_account: null,
      captain_team_name: "Alpha",
      updated_at: "2026-08-18T00:00:00Z",
    },
    deadlock_profile: {
      user_id: "u_profile",
      rank: "Oracle",
      subrank: 4,
      playtime: "1001-1500",
      roles: ["Carry"],
      pool: ["Abrams", "Haze", "Ivy"],
      captain_priority: "yes",
      updated_at: "2026-08-18T00:00:00Z",
    },
    dream_slots: [
      {
        user_id: "u_profile",
        slot_number: 3,
        allowed_roles: ["Support"],
        desired_heroes: ["Ivy"],
        updated_at: null,
      },
    ],
  });

  expect(workspace.captainPreference).toBe("Повысить");
  expect(workspace.dreamSlots).toHaveLength(6);
  expect(workspace.dreamSlots[2]).toMatchObject({
    slot_number: 3,
    allowed_roles: ["Support"],
    desired_heroes: ["Ivy"],
  });
  expect(captainPreferenceFromApi("no")).toBe("Понизить");
  expect(parseProfileTab("captain")).toBe("captain");
});

test("captain tab is server seeded and saves through one atomic endpoint", async ({
  page,
}, testInfo) => {
  test.skip(!["desktop", "mobile-layout"].includes(testInfo.project.name), "Profile UI contract is covered on desktop and phone layouts.");
  await authenticateTestUser(page);
  const browserReads: string[] = [];
  const writes: string[] = [];

  page.on("request", (request) => {
    const url = new URL(request.url());
    if (
      request.method() === "GET" &&
      [
        "/api/v1/profiles/me/deadlock/dream-slots",
        "/api/v1/content/game-assets",
      ].includes(url.pathname)
    ) {
      browserReads.push(`${request.method()} ${url.pathname}`);
    }
    if (
      request.method() === "PUT" &&
      url.pathname.startsWith("/api/v1/profiles/me")
    ) {
      writes.push(url.pathname);
    }
  });

  await page.goto("/profile/me?tab=captain");
  await expect(
    page.getByRole("button", { name: "Профиль капитана" })
  ).toHaveClass(/active/);
  await expect(page.getByTestId("profile-captain-team-name")).toHaveValue(
    "OldTeam"
  );

  await page.getByTestId("profile-captain-team-name").fill("Atomic Team");
  await page.getByTestId("profile-save-captain-button").click();
  await expect(page.getByTestId("profile-save-captain-button")).toContainText(
    "Сохранено"
  );

  expect(browserReads).toEqual([]);
  expect(writes).toEqual(["/api/v1/profiles/me/captain"]);
});

test("stored captain priority is visible after SSR and tab URL stays shareable", async ({
  page,
}, testInfo) => {
  test.skip(!["desktop", "mobile-layout"].includes(testInfo.project.name), "Profile UI contract is covered on desktop and phone layouts.");
  await authenticateTestUser(page, [
    { name: "captain-priority-yes-smoke", value: "1" },
  ]);

  await page.goto("/profile/me?tab=tournament");
  await expect(
    page.getByTestId("profile-pill-повысить")
  ).toHaveClass(/active/);

  await page.getByRole("button", { name: "Профиль капитана" }).click();
  await expect(page).toHaveURL(/[?&]tab=captain(?:&|$)/);
  await page.getByRole("button", { name: "Аккаунт" }).click();
  await expect(page).toHaveURL(/[?&]tab=account(?:&|$)/);
});

test("profile tabs mount lazily and share the security config request", async ({
  page,
}, testInfo) => {
  test.skip(!["desktop", "mobile-layout"].includes(testInfo.project.name), "Profile UI contract is covered on desktop and phone layouts.");
  await authenticateTestUser(page);
  let securityConfigRequests = 0;
  page.on("request", (request) => {
    if (
      request.method() === "GET" &&
      new URL(request.url()).pathname === "/api/v1/auth/security-config"
    ) {
      securityConfigRequests += 1;
    }
  });

  await page.goto("/profile/me?tab=tournament");
  await expect(page.getByTestId("profile-save-account-button")).toHaveCount(0);
  expect(securityConfigRequests).toBe(0);

  await page.getByRole("button", { name: "Аккаунт", exact: true }).click();
  await expect(page.getByTestId("profile-save-account-button")).toBeVisible();
  await expect.poll(() => securityConfigRequests).toBe(1);

  await page.getByRole("button", { name: "Турнирный профиль", exact: true }).click();
  await page.getByRole("button", { name: "Аккаунт", exact: true }).click();
  await expect(page.getByTestId("profile-save-account-button")).toBeVisible();
  expect(securityConfigRequests).toBe(1);
});

test("atomic captain editor preserves hero picker layout and save semantics", async ({
  page,
}, testInfo) => {
  test.skip(!["desktop", "mobile-layout"].includes(testInfo.project.name), "Profile UI contract is covered on desktop and phone layouts.");
  await authenticateTestUser(page);
  const requestBodies: CaptainPayload[] = [];

  await page.route("**/api/v1/profiles/me/captain", async (route) => {
    if (route.request().method() !== "PUT") {
      await route.fallback();
      return;
    }
    const requestBody = route.request().postDataJSON() as CaptainPayload;
    requestBodies.push(requestBody);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        captain_team_name: requestBody.captain_team_name,
        dream_slots: requestBody.slots.map((slot) => ({
          user_id: "u_lisalexy",
          ...slot,
          updated_at: new Date().toISOString(),
        })),
      }),
    });
  });

  await page.goto("/profile/me?tab=captain");
  await expect(
    page.getByRole("heading", {
      name: "Автоматическое формирование команд для капитана",
    })
  ).toBeVisible();
  await expect(page.locator(".dream-hero-picker-panel")).toHaveCount(0);

  const firstSlotCard = page.locator(".dream-slot-card").first();
  const firstSlotHeroes = firstSlotCard.locator(".dream-selected-heroes");
  const firstSlotBadge = firstSlotCard.locator(".state-badge");
  const firstSlotToggle = page.getByTestId(
    "profile-dream-slot-1-heroes-toggle"
  );
  const teamNameInput = page.getByTestId("profile-captain-team-name");
  const saveButton = page.getByTestId("profile-save-captain-button");
  const cancelButton = page.getByTestId("profile-cancel-captain-button");
  const carryButton = firstSlotCard.getByRole("button", {
    name: "Carry",
    exact: true,
  });
  const supportButton = firstSlotCard.getByRole("button", {
    name: "Support",
    exact: true,
  });

  await expect(firstSlotBadge).toHaveText("Не настроен");
  await expect(teamNameInput).toHaveValue("OldTeam");
  await expect(saveButton).toBeDisabled();
  await expect(cancelButton).toBeDisabled();

  await teamNameInput.fill("SmokeTeam");
  await carryButton.click();
  await expect(saveButton).toBeEnabled();
  await saveButton.click();
  await expect(saveButton).toContainText("Сохранено");
  await expect(firstSlotBadge).toHaveText("Настроен");
  expect(requestBodies).toHaveLength(1);
  const roleOnlyRequest = requestBodies[0]!;
  expect(roleOnlyRequest).toMatchObject({
    captain_team_name: "SmokeTeam",
  });
  expect(roleOnlyRequest.slots[0]).toMatchObject({
    slot_number: 1,
    allowed_roles: ["Carry"],
    desired_heroes: [],
  });

  await supportButton.click();
  await expect(cancelButton).toBeEnabled();
  await cancelButton.click();
  await expect(carryButton).toHaveClass(/active/);
  await expect(supportButton).not.toHaveClass(/active/);
  await expect(saveButton).toBeDisabled();

  const emptyHeroesBox = await firstSlotHeroes.boundingBox();
  expect(emptyHeroesBox?.height).toBeGreaterThanOrEqual(52);
  await expect(firstSlotHeroes).toContainText("Герои не выбраны.");

  await firstSlotToggle.click();
  const picker = page.getByTestId("profile-dream-slot-1-hero-picker");
  await expect(picker).toBeVisible();
  await expect(page.locator(".dream-hero-picker-panel")).toHaveCount(1);
  const newlyCataloguedHero = page.getByTestId("profile-dream-slot-1-hero-source-new-hero");
  await expect(newlyCataloguedHero).toBeVisible();
  const pickerImages = picker.locator("img");
  const pickerImageCount = await pickerImages.count();
  expect(pickerImageCount).toBeGreaterThan(0);
  const gameAssetsResponse = await page.request.get("/api/v1/content/game-assets");
  expect(gameAssetsResponse.ok()).toBe(true);
  const gameAssets = await gameAssetsResponse.json() as {
    heroes: Array<{ name: string; image_url?: string | null; image_candidates?: string[] }>;
  };
  const imageAssetsByName = new Map(gameAssets.heroes.map((hero) => [hero.name, hero]));
  for (let imageIndex = 0; imageIndex < pickerImageCount; imageIndex += 1) {
    const image = pickerImages.nth(imageIndex);
    await image.scrollIntoViewIfNeeded();
    await expect.poll(
      () => image.evaluate(async (element) => {
        const pickerImage = element as HTMLImageElement;
        if (!pickerImage.complete) return false;
        try {
          await pickerImage.decode();
        } catch {
          return false;
        }
        return pickerImage.naturalWidth > 0 && pickerImage.naturalHeight > 0;
      }),
      { message: `Profile picker hero image ${imageIndex + 1} should decode`, timeout: 10_000 },
    ).toBe(true);
    const heroName = (await image.locator("xpath=ancestor::button").innerText()).trim();
    const imageAsset = imageAssetsByName.get(heroName);
    if (imageAsset?.image_url || imageAsset?.image_candidates?.length) {
      const expectedSources = [
        ...(imageAsset.image_candidates ?? []),
        imageAsset.image_url,
        `/assets/heroes/${encodeURIComponent(heroName.replaceAll(" ", "_"))}.png`,
      ].filter((source): source is string => Boolean(source));
      expect(expectedSources).toContain(await image.getAttribute("src"));
    }
  }
  const teammateGridBox = await page.locator(".teammate-grid").boundingBox();
  const pickerBox = await picker.boundingBox();
  expect(pickerBox?.width).toBeGreaterThanOrEqual(
    (teammateGridBox?.width ?? 0) - 2
  );

  const abrams = page.getByTestId("profile-dream-slot-1-hero-abrams");
  await abrams.click();
  await expect(abrams).toHaveClass(/selected/);
  await saveButton.click();
  await expect(saveButton).toContainText("Сохранено");
  await expect(page.locator(".dream-hero-picker-panel")).toHaveCount(0);
  expect(requestBodies).toHaveLength(2);
  const firstHeroRequest = requestBodies[1]!;
  expect(firstHeroRequest.slots[0]).toMatchObject({
    allowed_roles: ["Carry"],
    desired_heroes: ["Abrams"],
  });

  await firstSlotToggle.click();
  await page.getByTestId("profile-dream-slot-1-hero-apollo").click();
  await page.getByTestId("profile-dream-slot-1-hero-bebop").click();
  await page.getByTestId("profile-dream-slot-1-hero-billy").click();
  await page.getByTestId("profile-dream-slot-1-hero-calico").click();
  await expect(
    page.getByTestId("profile-dream-slot-1-hero-dynamo")
  ).toBeDisabled();

  await saveButton.click();
  await expect(saveButton).toContainText("Сохранено");
  await expect(saveButton).toBeDisabled();
  await expect(cancelButton).toBeDisabled();
  expect(requestBodies).toHaveLength(3);
  const finalRequest = requestBodies[2]!;
  expect(finalRequest.slots[0]).toMatchObject({
    slot_number: 1,
    allowed_roles: ["Carry"],
    desired_heroes: ["Abrams", "Apollo", "Bebop", "Billy", "Calico"],
  });

  if ((page.viewportSize()?.width ?? 0) <= 820) {
    const heroPositions = await firstSlotHeroes
      .locator(".dream-selected-hero")
      .evaluateAll((heroes) =>
        heroes.map((hero) => ({
          top: hero.getBoundingClientRect().top,
          width: hero.getBoundingClientRect().width,
        }))
      );
    expect(heroPositions).toHaveLength(5);
    expect(
      Math.max(...heroPositions.slice(0, 3).map(({ top }) => top)) -
        Math.min(...heroPositions.slice(0, 3).map(({ top }) => top))
    ).toBeLessThanOrEqual(1);
    expect(heroPositions[3].top).toBeGreaterThan(heroPositions[0].top);
    expect(
      new Set(heroPositions.slice(0, 3).map(({ width }) => Math.round(width)))
        .size
    ).toBe(1);
  }
});

test("public profile loads the local hero image when its catalog source fails", async ({ page }) => {
  let brokenCatalogSourceRequests = 0;
  await page.route("**/assets/heroes/missing-source-for-fallback-test.png", async (route) => {
    brokenCatalogSourceRequests += 1;
    await route.fulfill({ status: 200, contentType: "text/html", body: "not an image" });
  });
  await page.goto("/profile/lisalexy");
  const image = page.locator(".public-profile-hero img").first();
  await image.scrollIntoViewIfNeeded();
  await expect.poll(() => brokenCatalogSourceRequests).toBe(1);
  await expect(image).toHaveAttribute("src", "/assets/heroes/Abrams.png");
  await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);

  const apiImageResponse = await page.request.get(new URL(
    "/api/v1/content/game-assets/heroes/Abrams.png",
    page.url()
  ).toString(), { maxRedirects: 0 });
  expect(apiImageResponse.status()).toBe(307);
  expect(apiImageResponse.headers().location).toBe("/assets/heroes/Abrams.png");
  const redirectedImage = await page.request.get(new URL("/assets/heroes/Abrams.png", page.url()).toString());
  expect(redirectedImage.status()).toBe(200);
  expect(redirectedImage.headers()["content-type"]).toMatch(/^image\/png/u);
});

test("public profile shell is ready while a lazy hero image is pending", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "mobile-layout", "The pending-image profile readiness contract runs once on mobile.");

  const heroImageBytes = await readFile(path.resolve(process.cwd(), "public/assets/heroes/Apollo.png"));
  let releaseHeldImage!: () => void;
  const heldImage = new Promise<void>((resolve) => {
    releaseHeldImage = resolve;
  });
  let markImageRequestStarted!: () => void;
  const imageRequestStarted = new Promise<void>((resolve) => {
    markImageRequestStarted = resolve;
  });
  await page.route("**/api/v1/content/game-assets/heroes/Apollo.png", async (route) => {
    markImageRequestStarted();
    await heldImage;
    await route.fulfill({ status: 200, contentType: "image/png", body: heroImageBytes });
  });

  try {
    await assertPublicProfileShell(page, "/profile/lisalexy", "Профиль игрока");

    const image = page.locator('.public-profile-hero img[src="/api/v1/content/game-assets/heroes/Apollo.png"]');
    await image.scrollIntoViewIfNeeded();
    await imageRequestStarted;
    await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBe(0);
    const boxWhileImageIsPending = await image.boundingBox();
    expect(boxWhileImageIsPending?.width).toBeGreaterThan(0);
    expect(boxWhileImageIsPending?.height).toBeGreaterThan(0);
    const overflowWhileImageIsPending = await page.evaluate(() => (
      Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth)
    ));
    expect(overflowWhileImageIsPending).toBeLessThanOrEqual(2);

    const imageResponsePromise = page.waitForResponse((response) => (
      response.url().endsWith("/api/v1/content/game-assets/heroes/Apollo.png")
    ));
    releaseHeldImage();
    const imageResponse = await imageResponsePromise;
    expect(imageResponse.status()).toBe(200);
    await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
    const boxAfterImageLoad = await image.boundingBox();
    expect(boxAfterImageLoad?.x).toBeCloseTo(boxWhileImageIsPending?.x ?? 0, 1);
    expect(boxAfterImageLoad?.y).toBeCloseTo(boxWhileImageIsPending?.y ?? 0, 1);
    expect(boxAfterImageLoad?.width).toBeCloseTo(boxWhileImageIsPending?.width ?? 0, 1);
    expect(boxAfterImageLoad?.height).toBeCloseTo(boxWhileImageIsPending?.height ?? 0, 1);
  } finally {
    releaseHeldImage();
  }
});

test("Draft hero image advances from a failed valid CDN source to a decoded alternative", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "The focused Draft image failure path runs once on desktop.");
  const draftPublic = path.resolve(process.cwd(), "../platform_draft/public");
  const [indexHtml, appScript, coreScript, heroesScript, styles, alternatePng] = await Promise.all([
    readFile(path.join(draftPublic, "index.html"), "utf8"),
    readFile(path.join(draftPublic, "app.js"), "utf8"),
    readFile(path.join(draftPublic, "draft-core.js"), "utf8"),
    readFile(path.join(draftPublic, "heroes.js"), "utf8"),
    readFile(path.join(draftPublic, "styles.css"), "utf8"),
    readFile(path.join(process.cwd(), "public", "assets", "heroes", "Abrams.png")),
  ]);
  const primaryUrl = "https://cdn.old-sparky.com/draft/heroes/v1/future-hero.webp";
  const alternateUrl = "https://cdn.old-sparky.com/draft/heroes/v1/future-hero-alt.webp";
  let primaryRequests = 0;
  let alternateRequests = 0;

  await page.route("https://pagead2.googlesyndication.com/**", (route) => route.abort());
  await page.route("**/draft", (route) => route.fulfill({ status: 200, contentType: "text/html", body: indexHtml }));
  await page.route("http://127.0.0.1:3100/draft/app.js", (route) => route.fulfill({ status: 200, contentType: "text/javascript", body: appScript }));
  await page.route("http://127.0.0.1:3100/draft/draft-core.js", (route) => route.fulfill({ status: 200, contentType: "text/javascript", body: coreScript }));
  await page.route("http://127.0.0.1:3100/draft/heroes.js", (route) => route.fulfill({ status: 200, contentType: "text/javascript", body: heroesScript }));
  await page.route("http://127.0.0.1:3100/draft/styles.css", (route) => route.fulfill({ status: 200, contentType: "text/css", body: styles }));
  await page.route("http://127.0.0.1:3100/draft/api/heroes", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ heroes: [{
      id: "future-hero",
      name: "Future Hero",
      image: primaryUrl,
      imageCandidates: [primaryUrl, alternateUrl],
    }] }),
  }));
  await page.route(primaryUrl, async (route) => {
    primaryRequests += 1;
    await route.fulfill({ status: 404, contentType: "text/plain", body: "missing primary image" });
  });
  await page.route(alternateUrl, async (route) => {
    alternateRequests += 1;
    await route.fulfill({ status: 200, contentType: "image/png", body: alternatePng });
  });

  await page.goto("/draft");
  await expect(page.getByRole("heading", { name: "Драфты" })).toBeVisible();
  await page.getByRole("button", { name: "Соло" }).click();
  await page.getByRole("button", { name: "Начать соло-драфт" }).click();
  const image = page.locator(".hero-card img").first();
  await expect(image).toHaveAttribute("src", alternateUrl);
  await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
  expect(primaryRequests).toBe(1);
  expect(alternateRequests).toBe(1);
});
