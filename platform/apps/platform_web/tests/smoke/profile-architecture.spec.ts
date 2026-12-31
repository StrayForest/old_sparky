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
      banner_removed: true,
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

  expect(workspace.profile.bannerRemoved).toBe(true);
  expect(workspace.captainPreference).toBe("Повысить");
  expect(workspace.dreamSlots).toHaveLength(6);
  expect(workspace.dreamSlots[2]).toMatchObject({
    slot_number: 3,
    allowed_roles: ["Support"],
    desired_heroes: ["Ivy"],
  });
  expect(captainPreferenceFromApi("no")).toBe("Понизить");
  expect(parseProfileTab("captain")).toBe("captain");
  expect(parseProfileTab("instructions")).toBe("instructions");
});

test("profile instructions expand independently and link to settings without editing the profile", async ({ page }) => {
  await authenticateTestUser(page);
  const writes: string[] = [];
  page.on("request", (request) => {
    if (request.method() !== "GET" && new URL(request.url()).pathname.startsWith("/api/v1/profiles/me")) {
      writes.push(request.method());
    }
  });
  await page.goto("/profile/me?tab=instructions");
  const tab = page.getByRole("tab", { name: "Инструкции" });
  await expect(tab).toHaveAttribute("aria-selected", "true");
  await expect(tab).toHaveAccessibleDescription("Обязательно к ознакомлению");
  const danger = "rgb(251, 113, 133)";
  for (const selector of ["svg", "small"]) {
    await expect(tab.locator(selector)).toBeVisible();
    await expect(tab.locator(selector)).toHaveCSS("color", danger);
  }
  await expect(tab).not.toHaveCSS("color", danger);
  await expect(page.locator(".profile-card")).toBeVisible();
  const panel = page.getByRole("tabpanel", { name: "Инструкции" });
  const headings = panel.locator("summary");
  await expect(headings).toHaveText(["Игровые данные", "Капитан", "Личные данные", "Замена"]);
  await expect(panel.locator("details[open]")).toHaveCount(0);
  const tabSize = await tab.evaluate((element) => getComputedStyle(element).fontSize);
  await expect(headings.first()).toHaveCSS("font-size", tabSize);
  await headings.first().click();
  await expect(panel.getByText(/в момент завершения этапа «Подтверждение участия» на странице турнира\./)).toBeVisible();
  await headings.nth(1).press("Enter");
  await headings.nth(2).click();
  await headings.nth(3).click();
  await expect(panel.locator("details[open]")).toHaveCount(4);
  await expect(panel.locator("p > strong")).toHaveText([
    /Данные игрока фиксируются/,
    "Система автоматически назначает капитана каждой команды.",
    /с учётом пожеланий капитанов, но на первом месте будет баланс команд\.$/,
    "Ради соблюдения баланса не все пожелания могут быть соблюдены.",
    "Каждая команда автоматически получает одного запасного игрока.",
  ]);
  await expect(panel.locator("p > em")).toHaveText([
    "Держите игровые данные актуальными.",
    "Даже при пониженной вероятности вы можете стать капитаном.",
  ]);
  await expect(panel.getByText(/с учётом его пожеланий\.$/)).toBeVisible();
  await expect(panel.getByText(/задаст случайное название для команды\.$/)).toBeVisible();
  await expect(panel.getByText("Других замен не предусмотрено.", { exact: true })).toBeVisible();
  await headings.first().click();
  await expect(panel.locator("details[open]")).toHaveCount(3);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

  async function expectSettingsPanel(label: string) {
    await expect(page.getByRole("tab", { name: label })).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("tabpanel", { name: label })).toBeVisible();
    // History and focus can change before React unmounts the instructions.
    await expect(page.locator("#panel-instructions details")).toHaveCount(0);
  }

  async function expectClosedInstructions() {
    await expect(page).toHaveURL("/profile/me?tab=instructions");
    await expect(tab).toHaveAttribute("aria-selected", "true");
    await expect(panel).toBeVisible();
    await expect(headings).toHaveCount(4);
    await expect(panel.locator("details[open]")).toHaveCount(0);
  }

  await page.getByRole("tab", { name: "Капитан" }).click();
  await expectSettingsPanel("Капитан");
  await tab.click();
  await expectClosedInstructions();

  const jumps = [
    { text: "можно повысить", label: "Игровые данные", id: "tournament", section: 1 },
    { text: "укажите пожелания", label: "Капитан", id: "captain", section: 1 },
    { text: "Если данные", label: "Капитан", id: "captain", section: 1 },
    { text: "укажите Discord", label: "Личные данные", id: "personal", section: 2 },
  ];
  for (const { text, label, id, section } of jumps) {
    const shortcut = panel.locator("p").filter({ hasText: text }).getByRole("button", { name: label });
    await headings.nth(section).click();
    await expect(shortcut.locator("svg")).toBeVisible();
    await expect(shortcut).toHaveCSS("font-weight", "700");
    await shortcut.click();
    await expect(page).toHaveURL("/profile/me?tab=" + id);
    await expect(page.getByRole("tab", { name: label })).toBeFocused();
    await expectSettingsPanel(label);
    await page.goBack();
    await expectClosedInstructions();
  }
  expect(writes).toEqual([]);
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
      writes.push(url.pathname + " " + request.headers()["x-profile-owner"]);
    }
  });

  await page.goto("/profile/me?tab=captain");
  await expect(page.getByRole("tab", { name: "Капитан" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("profile-captain-team-name")).toHaveCount(0);
  await page.getByRole("button", { name: "Изменить — Название команды" }).click();
  const field = page.getByTestId("profile-captain-team-name");
  await expect(field).toHaveValue("OldTeam");
  await expect(field).toHaveAttribute("maxlength", "15");
  await page.clock.install();
  await field.fill("Atomic Team");
  await page.clock.fastForward(1000);
  await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
  expect(writes).toEqual([]);
  await field.press("Enter");
  await expect(page.getByTestId("profile-save-status")).toContainText("Сохранено");

  expect(browserReads).toEqual([]);
  expect(writes).toEqual(["/api/v1/profiles/me/captain u_lisalexy"]);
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
  const roles = await page.locator(".role-options").boundingBox();
  const priority = await page.getByRole("group", { name: "Вероятность стать капитаном" }).boundingBox();
  expect(priority!.y).toBeGreaterThan(roles!.y + roles!.height);
  const selectedRank = page.locator(".profile-league [aria-pressed=true]");
  await expect(selectedRank).toHaveCSS("border-top-width", "0px");
  await expect(selectedRank).toHaveCSS("box-shadow", "none");

  await page.getByRole("tab", { name: "Капитан" }).click();
  await expect(page).toHaveURL(/[?&]tab=captain(?:&|$)/);
  await page.getByRole("tab", { name: "Безопасность" }).click();
  await expect(page).toHaveURL(/[?&]tab=account(?:&|$)/);
  await page.getByRole("button", { name: "Меню профиля" }).click();
  await page.getByRole("menuitem", { name: "Профиль игрока" }).click();
  await expect(page).toHaveURL("/profile/me");
  await expect(page.getByRole("tab", { name: "Игровые данные" })).toHaveAttribute("aria-selected", "true");
  await page.goBack();
  await expect(page.getByRole("tab", { name: "Безопасность" })).toHaveAttribute("aria-selected", "true");
  await page.goForward();
  await expect(page.getByRole("tab", { name: "Игровые данные" })).toHaveAttribute("aria-selected", "true");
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
  await expect(page.getByTestId("profile-edit-email")).toHaveCount(0);
  expect(securityConfigRequests).toBe(0);

  await page.getByRole("tab", { name: "Безопасность", exact: true }).click();
  await expect(page.getByTestId("profile-edit-email")).toBeVisible();
  await expect.poll(() => securityConfigRequests).toBe(1);

  await page.getByRole("tab", { name: "Игровые данные", exact: true }).click();
  await page.getByRole("tab", { name: "Безопасность", exact: true }).click();
  await expect(page.getByTestId("profile-edit-email")).toBeVisible();
  expect(securityConfigRequests).toBe(1);
});

test("captain saves only valid atomic snapshots and keeps collapsed roles and portraits visible", async ({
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
  await expect(page.locator(".profile-teammate")).toHaveCount(6);
  const toggle = page.getByTestId("profile-dream-slot-1-heroes-toggle");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await page.getByTestId("profile-dream-slot-1-hero-abrams").click();
  await expect(page.getByTestId("profile-captain-validation")).toContainText("Выберите хотя бы одну роль");
  await page.getByRole("tab", { name: "Мои герои" }).click();
  // The mock adds a forward-compatible catalog entry to the 44 bundled names.
  await expect(page.locator(".profile-heroes .profile-portraits button")).toHaveCount(45);
  await expect(page.getByRole("button", { name: "Source New Hero" })).toBeVisible();
  const selectedHero = page.locator(".profile-heroes .profile-portraits [aria-pressed=true]").first();
  await expect(selectedHero).toHaveCSS("border-top-width", "0px");
  await expect(selectedHero.locator("svg")).toBeVisible();
  await page.getByRole("tab", { name: "Капитан" }).click();
  expect(requestBodies).toHaveLength(0);
  const slot = page.locator(".profile-teammate").first();
  await slot.getByRole("button", { name: "Carry", exact: true }).click();
  await slot.getByRole("button", { name: "Support", exact: true }).click();
  await expect(toggle).toHaveCSS("background-image", /linear-gradient/);
  await expect(toggle).toHaveCSS("border-left-width", "0px");
  await expect(toggle).toHaveCSS("box-shadow", "none");
  await expect(slot.locator("#profile-dream-slot-1")).toHaveCSS("background-image", "none");
  for (const control of [slot.locator(".creation-inline"), slot.getByRole("button", { name: "Carry", exact: true }),
    page.getByTestId("profile-dream-slot-1-hero-abrams")]) {
    await expect(control).toHaveCSS("border-top-width", "0px");
    await expect(control).toHaveCSS("box-shadow", "none");
  }
  for (const hero of ["apollo", "bebop", "billy", "calico"]) {
    await page.getByTestId("profile-dream-slot-1-hero-" + hero).click();
  }
  await expect(page.getByTestId("profile-dream-slot-1-hero-dynamo")).toBeDisabled();
  await toggle.click();
  await page.mouse.move(0, 0);
  await expect(toggle).toHaveCSS("background-image", "none");
  await expect(toggle).toContainText("Carry · Support");
  await expect(toggle.locator("img")).toHaveCount(5);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByTestId("profile-save-status")).toHaveText("Сохранено");
  const last = requestBodies.at(-1)!;
  expect(last.slots).toHaveLength(6);
  expect(last.slots[0]).toMatchObject({
    allowed_roles: ["Carry", "Support"],
    desired_heroes: ["Abrams", "Apollo", "Bebop", "Billy", "Calico"],
  });
  expect(requestBodies.every((body) => body.slots[0].allowed_roles.length > 0)).toBe(true);
  const reserve = page.getByTestId("profile-dream-slot-6-heroes-toggle");
  await reserve.click();
  await expect(reserve).toHaveCSS("background-image", /linear-gradient/);
  await expect(reserve).toHaveCSS("border-left-width", "0px");
});

test("profile autosave coalesces changes and serializes the latest draft through a stale response", async ({ page }) => {
  await authenticateTestUser(page);
  const writes: { rank: string; pool: string[] }[] = [];
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/v1/profiles/me/deadlock", async (route) => {
    const body = route.request().postDataJSON();
    writes.push(body);
    if (writes.length === 1) await held;
    await route.fulfill({ json: body });
  });
  await page.goto("/profile/me");
  await page.clock.install();
  await page.clock.fastForward(1000);
  expect(writes).toHaveLength(0);
  await page.getByTestId("profile-pill-phantom").click();
  await page.getByTestId("profile-pill-eternus").click();
  await page.clock.fastForward(1000);
  expect(writes).toHaveLength(0);
  await page.getByTestId("profile-pill-phantom").click();
  await expect.poll(() => writes.length).toBe(1);
  await page.getByTestId("profile-pill-oracle").click();
  await page.getByRole("tab", { name: "Мои герои" }).click();
  await page.getByRole("button", { name: "Герой 2" }).click();
  await page.getByRole("searchbox").fill("Nurse");
  await page.getByRole("button", { name: "Nurse Harrow" }).click();
  await page.clock.fastForward(1000);
  expect(writes).toHaveLength(1);
  release();
  await expect(page.getByTestId("profile-save-status")).toHaveText("Сохранено");
  expect(writes).toHaveLength(2);
  expect(writes[1]).toMatchObject({ rank: "Oracle", pool: ["Abrams", "Nurse Harrow", "Bebop"] });
  await expect(page.locator(".profile-card-stats")).toContainText("Oracle VI");
});

test("logout drains the current profile write and the latest draft in order", async ({ page }) => {
  await authenticateTestUser(page);
  const calls: string[] = [];
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/v1/profiles/me/deadlock", async (route) => {
    const body = route.request().postDataJSON();
    calls.push(body.rank + " " + route.request().headers()["x-profile-owner"]);
    if (calls.length === 1) await held;
    await route.fulfill({ json: body });
  });
  await page.route("**/api/v1/auth/logout", async (route) => {
    calls.push("logout");
    await route.fulfill({ status: 204 });
  });
  await page.goto("/profile/me");
  const warns = () => page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", { cancelable: true })));
  expect(await warns()).toBe(false);
  await page.getByTestId("profile-pill-phantom").click();
  await expect.poll(() => calls.length).toBe(1);
  await page.getByTestId("profile-pill-oracle").click();
  expect(await warns()).toBe(true);
  await page.getByRole("button", { name: "Меню профиля" }).click();
  await page.getByTestId("profile-logout-button").click();
  await expect(page.getByTestId("profile-logout-button")).toBeDisabled();
  expect(calls).toEqual(["Phantom u_lisalexy"]);
  release();
  await expect(page).toHaveURL(/\/$/u);
  expect(calls).toEqual(["Phantom u_lisalexy", "Oracle u_lisalexy", "logout"]);
});

test("rejected owner keeps changes unsaved until intentional sign-out", async ({ page }) => {
  await authenticateTestUser(page);
  let logoutCount = 0;
  await page.route("**/api/v1/profiles/me", async (route) => {
    await route.fulfill({ status: 409, json: { detail: "Profile owner changed. Reload the page before saving." } });
  });
  await page.route("**/api/v1/auth/logout", async (route) => {
    logoutCount++;
    await route.fulfill({ status: 204 });
  });
  await page.goto("/profile/me?tab=personal");
  await page.getByRole("switch", { name: "Discord" }).click();
  await page.getByRole("button", { name: "Меню профиля" }).click();
  await page.getByTestId("profile-logout-button").click();
  await expect(page.getByTestId("profile-personal-validation")).toContainText("Аккаунт изменился");
  expect(await page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", { cancelable: true })))).toBe(true);
  expect(logoutCount).toBe(0);
  await page.getByRole("menuitem", { name: "Выйти без сохранения" }).click();
  await expect(page).toHaveURL(/\/$/u);
  expect(logoutCount).toBe(1);
});

test("contact privacy is independent, retries explicitly and omits unrelated account fields", async ({ page }) => {
  await authenticateTestUser(page);
  const writes: Record<string, unknown>[] = [];
  await page.route("**/api/v1/profiles/me", async (route) => {
    const body = route.request().postDataJSON();
    writes.push(body);
    await route.fulfill(writes.length === 1 ? { status: 503, json: { detail: "Недоступно" } }
      : { json: { user_id: "u_lisalexy", display_name: "lisalexy", ...body } });
  });
  await page.goto("/profile/me?tab=personal");
  const card = page.locator(".profile-card");
  await expect(card.getByRole("button", { name: "Скопировать Discord" })).toBeVisible();
  await expect(card.getByRole("button", { name: "Скопировать Telegram" })).toHaveCount(0);
  await page.getByRole("button", { name: "Изменить — Ник" }).click();
  await page.getByTestId("profile-nickname").fill("Ol");
  await page.getByTestId("profile-nickname").fill("🐈");
  await expect(page.getByText("Ник должен содержать от 2 до 15 символов.")).toBeVisible();
  await page.getByRole("switch", { name: "Discord" }).click();
  await expect(card).not.toContainText("lisalexy#4821");
  await expect(card.getByRole("button", { name: "Скопировать Discord" })).toHaveCount(0);
  await expect(page.getByTestId("profile-personal-validation")).toContainText("Недоступно");
  expect(writes).toEqual([{ show_discord: false }]);
  await page.getByRole("button", { name: "Повторить", exact: true }).click();
  await expect.poll(() => writes.length).toBe(2);
  await page.getByRole("button", { name: "Изменить — Telegram" }).click();
  await page.getByTestId("profile-telegram").fill("@player");
  await expect(page.getByRole("switch", { name: "Telegram" })).toHaveAttribute("aria-checked", "true");
  await expect(card.getByRole("link")).toHaveCount(0);
  await card.getByRole("button", { name: "Скопировать Telegram" }).click();
  await expect(card.getByRole("button", { name: "Telegram: скопировано" })).toBeDisabled();
  await expect.poll(() => writes.at(-1)).toEqual({ telegram_account: "@player" });
  expect(writes).toHaveLength(3);
});

for (const [label, field] of [["Discord", "discord"], ["Telegram", "telegram"]]) {
  test(label + " confirms the handle and visibility in one write, including retries", async ({ page }) => {
    await authenticateTestUser(page);
    const writes: Record<string, unknown>[] = [];
    await page.route("**/api/v1/profiles/me", async (route) => {
      const body = route.request().postDataJSON();
      writes.push(body);
      await route.fulfill(writes.length <= 2
        ? { status: 503, json: { detail: "Недоступно" } }
        : { json: { user_id: "u_lisalexy", display_name: "lisalexy", ...body } });
    });
    await page.goto("/profile/me?tab=personal");
    await page.clock.install();
    const toggle = page.getByRole("switch", { name: label });
    const edit = page.getByRole("button", { name: "Изменить — " + label });
    const input = page.getByTestId("profile-" + field);
    const contact = page.locator(".profile-card").getByRole("group", { name: label });
    const hidden = { [field + "_account"]: "private_player", ["show_" + field]: false };
    const status = page.getByTestId("profile-save-status");

    await edit.click();
    await input.fill(" private_player ");
    await expect(contact).toContainText("private_player");
    if (field === "discord") await toggle.locator("svg").click();
    else await toggle.click();
    for (const attempt of [1, 2]) {
      await expect.poll(() => writes.length).toBe(attempt);
      await expect(status).toContainText("Недоступно");
      await page.clock.fastForward(1000);
      await expect(toggle).toHaveAttribute("aria-checked", "false");
      await expect(contact.getByRole("button")).toHaveCount(0);
      expect(writes).toEqual(Array(attempt).fill(hidden));
      await status.getByRole("button", { name: "Повторить" }).click();
    }
    await expect(status).toHaveText("Сохранено");
    expect(writes).toEqual([hidden, hidden, hidden]);

    await edit.click();
    await input.fill("public_player");
    await expect(contact).not.toContainText("public_player");
    await toggle.press(field === "discord" ? "Space" : "Enter");
    await expect(status).toHaveText("Сохранено");
    await expect(contact).toContainText("public_player");
    expect(writes.slice(3)).toEqual([{ [field + "_account"]: "public_player", ["show_" + field]: true }]);

    await edit.click();
    await input.fill("discarded");
    await input.press("Escape");
    await expect(contact).toContainText("public_player");
    await edit.click();
    await input.fill("");
    await toggle.locator("span").click();
    await expect(status).toHaveText("Сохранено");
    await expect(contact.getByRole("button")).toHaveCount(0);
    expect(writes.slice(4)).toEqual([{ [field + "_account"]: null, ["show_" + field]: false }]);
  });
}

test("pencil preview stays out of debounce, focus changes and pagehide until explicit confirmation", async ({ page }) => {
  await authenticateTestUser(page);
  const writes: Record<string, unknown>[] = [];
  await page.route("**/api/v1/profiles/me", async (route) => {
    const body = route.request().postDataJSON();
    writes.push(body);
    await route.fulfill({ json: { user_id: "u_lisalexy", display_name: "lisalexy", ...body } });
  });
  await page.goto("/profile/me?tab=personal");
  await page.clock.install();
  const name = page.getByRole("textbox", { name: "Ник", exact: true });
  const edit = page.getByRole("button", { name: "Изменить — Ник" });
  const card = page.locator(".profile-card-name");
  const original = await name.inputValue();
  // Activating a lower control can scroll the mobile viewport. Compare
  // document coordinates so any actual layout movement still fails.
  const layout = () => name.evaluate((node) => {
    const { x, y, width, height } = node.getBoundingClientRect();
    return { x: x + window.scrollX, y: y + window.scrollY, width, height };
  });
  const bounds = await layout();
  await page.getByRole("switch", { name: "Discord" }).click();
  await edit.click();
  expect(await layout()).toEqual(bounds);
  await expect.poll(() => name.evaluate((node: HTMLInputElement) => [node.selectionStart, node.selectionEnd]))
    .toEqual([0, original.length]);
  await name.fill("DraftPlayer");
  await expect(card).toContainText("DraftPlayer");
  await name.blur();
  await page.clock.fastForward(1500);
  await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
  await expect.poll(() => writes.length).toBe(1);
  expect(writes).toEqual([{ show_discord: false }]);
  await name.press("Escape");
  await expect(name).toHaveValue(original);
  await expect(card).toContainText(original);
  await edit.click();
  await name.fill("NextPlayer");
  await page.getByRole("switch", { name: "Discord" }).click();
  await page.clock.fastForward(1000);
  await expect(page.getByTestId("profile-save-status")).toHaveText("Сохранено");
  expect(writes.slice(1)).toEqual([{ display_name: "NextPlayer" }, { show_discord: true }]);
});

test("profile card fills square hero slots without stretching and keeps empty slots square", async ({ page }, testInfo) => {
  if (testInfo.project.name === "desktop") await page.setViewportSize({ width: 1440, height: 768 });
  await authenticateTestUser(page);
  await page.goto("/profile/me?tab=heroes");
  const slots = page.locator(".profile-card-heroes > div");
  const names = ["Abrams", "Apollo", "Bebop"];
  await expect(slots.locator("span")).toHaveText(names);
  await slots.first().scrollIntoViewIfNeeded();
  const sizes = () => slots.evaluateAll((items) => items.map((slot) => [slot.clientWidth, slot.clientHeight]));
  const filled = await sizes();
  for (const [index, [width, height]] of filled.entries()) {
    const image = slots.nth(index).locator("img");
    await expect(image).toHaveCSS("object-fit", "cover");
    await expect.poll(() => image.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);
    expect(await image.evaluate((img) => [img.clientWidth, img.clientHeight])).toEqual([width, height]);
    expect(width).toBe(height);
  }
  for (const name of names) {
    await page.getByRole("button", { name: "Убрать " + name, exact: true }).click();
  }
  await expect(slots.locator("img")).toHaveCount(0);
  expect(await sizes()).toEqual(filled);
});

test("profile card keeps its dimensions with hidden and long handles and shared copy feedback", async ({ page }) => {
  await authenticateTestUser(page);
  await page.goto("/profile/me");
  const hours = await page.getByTestId("profile-hours").boundingBox();
  const subrank = await page.getByTestId("profile-pill-vi").boundingBox();
  expect(Math.abs(hours!.y + hours!.height / 2 - subrank!.y - subrank!.height / 2)).toBeLessThan(1);
  await page.getByTestId("profile-pill-semi-support").click();
  const card = page.locator(".profile-card");
  await expect(card.locator(".profile-card-roles svg")).toHaveCount(4);
  await expect(card.locator(".profile-card-heroes span")).toHaveCount(3);
  await page.getByRole("tab", { name: "Личные данные" }).click();
  await page.getByRole("switch", { name: "Discord" }).click();
  await expect(card.getByRole("button")).toHaveCount(0);
  await expect(card.getByText("не указано", { exact: true })).toHaveCount(2);
  const size = () => card.evaluate((node) => {
    const { width, height } = node.getBoundingClientRect();
    return [width, height];
  });
  const empty = await size();
  await page.getByRole("switch", { name: "Discord" }).click();
  for (const label of ["Discord", "Telegram"]) {
    await page.getByRole("button", { name: "Изменить — " + label }).click();
    const input = page.getByRole("textbox", { name: label });
    await input.fill(label + "x".repeat(53));
    await input.press("Enter");
  }
  const visible = await size();
  expect(visible).toEqual(empty);
  for (const [label, target] of [["Discord", "span"], ["Telegram", "svg"]]) {
    const group = card.getByRole("group", { name: label });
    await group.getByRole("button").locator(target).click();
    await expect(group.getByRole("button", { name: label + ": скопировано" })).toBeDisabled();
    await expect(group.locator(".lucide-check")).toBeVisible();
    expect(await size()).toEqual(empty);
  }
  console.info("Profile card dimensions", { viewport: page.viewportSize()?.width, empty, visible, copied: await size() });
  expect(await card.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
});

test("security keeps Steam unlink confirmation inline and honors cancellation", async ({ page }) => {
  await authenticateTestUser(page);
  let unlinks = 0;
  await page.route("**/api/v1/auth/identities/steam", async (route) => {
    expect(route.request().method()).toBe("DELETE");
    unlinks++;
    await route.fulfill({ json: { id: "u_lisalexy", display_name: "lisalexy", email: "player@example.com",
      roles: [], has_password: true, steam_linked: false, steam_id: null, can_unlink_steam: false } });
  });
  await page.goto("/profile/me?tab=account");
  const security = page.locator(".profile-security");
  await expect(security.locator(".security-summary strong")).toHaveText(["Электронная почта", "Steam ID", "Пароль"]);
  const unlink = security.getByRole("button", { name: "Отвязать Steam" });
  await unlink.click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await security.getByRole("button", { name: "Нет" }).click();
  expect(unlinks).toBe(0);
  await unlink.click();
  await security.getByRole("button", { name: "Да", exact: true }).click();
  await expect(security.getByRole("button", { name: "Привязать Steam" })).toBeVisible();
  expect(unlinks).toBe(1);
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
