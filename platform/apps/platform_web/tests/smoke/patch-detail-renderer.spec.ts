import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";
import { expect, test } from "@playwright/test";
import type { Locator } from "@playwright/test";
import type { PlatformPatchAbilityStat, PlatformPatchDetail, PlatformPatchSection } from "../../lib/platform-types";
import { expectedPatchEndText, expectRenderedPatchChangeList, patchAcceptanceIssues } from "../support/patch-acceptance";

const patchIds = [
  "1848664643342973",
  "1848664643339845",
  "1847920302240420",
  "1846651706696737",
] as const;
const nursePatchId = "1847920302240420";
const nurseIntroductionPatchId = "1846651706696737";
const referenceImage = "https://assets-bucket.deadlock-api.com/assets-api-res/images/abilities/fixture/reference.png";
const locketReferenceChanges = [
  "Restorative Locket was reworked.",
  "Healing cooldown reduced.",
  "The item now references Healing Needles.",
  "Healing duration increased.",
  "The active is easier to use.",
  "Bonus health increased.",
  "Cooldown recovery improved.",
  "The effect now stacks once.",
  "Range increased.",
  "The follow-up effect is retained.",
  "A later general change remains outside the item list.",
];
const locketReferenceGroups = [{ heading_index: 0, description_start: 1, description_end: 10 }];
const rawPatchMarkupPattern = /STEAM_CLAN_LOC_IMAGE|clan\.fastly\.steamstatic\.com|\[\s*\/?\s*img\b|\[\s*url\b|\[\s*\/\s*\*\s*\]/iu;
const patchFixtures = Promise.all(patchIds.map(async (id) => (
  JSON.parse(await readFile(path.join(process.cwd(), "tests", "fixtures", "patch-details", `${id}.json`), "utf8")) as PlatformPatchDetail
)));

function sectionHeading(section: PlatformPatchSection): string {
  if (section.objective_key === "urn") return "Урна";
  if (section.objective_key === "unstable_rift") return "Нестабильный разлом";
  if (section.objective_key === "mid_boss") return "Mid Boss";
  return section.title;
}

function expectCleanPatchChanges(changes: string[]): void {
  for (const change of changes) {
    expect(rawPatchMarkupPattern.test(change)).toBe(false);
    expect(/^(?:Nurse|Медсестра|Mid Boss|Средний босс|Items|Heroes|Предметы|Герои)\s*:/iu.test(change.trim())).toBe(false);
    expect(/^-{2,}$/u.test(change.trim())).toBe(false);
  }
}

async function expectNoHorizontalOverflow(page: import("@playwright/test").Page) {
  const overflow = await page.evaluate(() => (
    Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth)
  ));
  expect(overflow).toBeLessThanOrEqual(2);
}

async function expectUnframedPatch(article: Locator) {
  const framed = await article.evaluate((element) => {
    const blocks = element.querySelectorAll(
      ".patch-section, .patch-section-header, .patch-change-group, .patch-ability, .patch-ability-stat, .patch-ability-tier",
    );
    return [element, ...blocks].filter((block) => {
      const style = getComputedStyle(block);
      return style.borderLeftWidth !== "0px" || style.borderRightWidth !== "0px"
        || style.boxShadow !== "none" || style.backgroundImage !== "none"
        || style.backgroundColor !== "rgba(0, 0, 0, 0)";
    }).map((block) => block.className);
  });
  expect(framed).toEqual([]);
}

async function savePatchCardScreenshot(
  locator: Locator,
  filename: string,
  artifactDirectory: string | undefined,
) {
  if (!artifactDirectory) return;
  await mkdir(artifactDirectory, { recursive: true, mode: 0o700 });
  await locator.screenshot({ path: path.join(artifactDirectory, filename) });
}

async function expectSemanticStatRows(rows: Locator, stats: PlatformPatchAbilityStat[]) {
  await expect(rows.locator(":scope > .patch-ability-stat")).toHaveCount(stats.length);
  for (const [index, stat] of stats.entries()) {
    const row = rows.locator(":scope > .patch-ability-stat").nth(index);
    await expect(row).toHaveAttribute("data-stat-type", stat.type ?? "unknown");
    await expect(row).toHaveAttribute("data-stat-unit", stat.unit ?? "unknown");
    await expect(row).toHaveAttribute("data-stat-tier", String(stat.tier ?? "base"));
    await expect(row).toHaveAttribute("data-has-scaling", stat.scaling ? "true" : "false");
    if (stat.identity) await expect(row).toHaveAttribute("data-stat-identity", stat.identity);
    await expect(row.locator("dt > span")).toHaveText(stat.label);
    await expect(row.locator("dd")).toHaveText(stat.value);
    await expect(row.locator("dt svg")).toHaveCount(1);
  }
}

async function expectStatLabelsKeepWords(locator: Locator) {
  const splitWords = await locator.locator(".patch-ability-stat dt span").evaluateAll((labels) => (
    labels.flatMap((label) => {
      const textNode = label.firstChild;
      if (!textNode || textNode.nodeType !== Node.TEXT_NODE) return [];
      const text = textNode.textContent ?? "";
      const broken: string[] = [];
      for (const match of text.matchAll(/\S+/gu)) {
        const word = match[0];
        const start = match.index;
        if (start === undefined) continue;
        const range = document.createRange();
        range.setStart(textNode, start);
        range.setEnd(textNode, start + word.length);
        if (range.getClientRects().length > 1) broken.push(word);
      }
      return broken;
    })
  ));
  expect(splitWords).toEqual([]);
}

test("patch punctuation matches the exact candidate archive and role", async ({ page }) => {
  const sourceSha = "e75cedce526ce1ad30ae99677f09bc998324b910";
  const label = "Хотфикс «Уличная потасовка»";
  const source = `${label}:`;
  for (const [candidate, expected] of [
    [{ role: "baseline", sourceSha }, source],
    [{ role: "target", sourceSha }, label],
    [{ role: "baseline", sourceSha: `${sourceSha.slice(0, -1)}1` }, label],
    [undefined, label],
  ] as const) {
    expect(expectedPatchEndText(source, candidate)).toBe(expected);
    await page.setContent(
      `<div id="section"><p class="patch-change-paragraph">${expected}</p></div>`
      + `<div id="ability"><h4 class="patch-change-heading">${expected}</h4></div>`,
    );
    await expectRenderedPatchChangeList(page.locator("#section"), [source], [], [], [], 3, candidate);
    await expectRenderedPatchChangeList(page.locator("#ability"), [source], [], [0], [], 4, candidate);
  }
});

test("four parsed patch DTOs render correct hero and ability ownership at mobile and desktop widths", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "This renderer replay checks both widths in one Chromium run.");
  test.setTimeout(120_000);
  expect(["STEAM_CLAN_LOC_IMAGE", "[img]", "[img src=\" \"][/img]", "[url=\"\"]label[/url]"]
    .every((value) => rawPatchMarkupPattern.test(value))).toBe(true);
  // These DTO fixtures pin source parsing and structure before translation; the
  // helper cases above and the live suite own translated-content acceptance.
  const fixtures = await patchFixtures;
  const acceptanceTemplate = fixtures[0];
  expect(acceptanceTemplate).toBeDefined();
  const acceptanceDetail = (
    content: string,
    changes: string[],
    sectionOverrides: Partial<PlatformPatchSection> = {},
  ): PlatformPatchDetail => ({
    ...acceptanceTemplate!,
    content,
    sections: [{
      kind: "general",
      title: "General",
      hero_name: null,
      changes,
      abilities: [],
      ...sectionOverrides,
    }],
  });
  const cleanFraction = acceptanceDetail(
    "[General]\nonly 50% as effective\n[Items]",
    ["На 50% от прежней эффективности"],
  );
  expect(patchAcceptanceIssues(cleanFraction)).toEqual([]);
  const cleanCanonicalAndNumeric = acceptanceDetail(
    "[Heroes]\nSolomon: Move Piece - Range increased\nSolomon: Move Piece - Placement improved\n[General]",
    ["Move Piece", "50% → 40%"],
    {
      kind: "hero",
      title: "Solomon",
      hero_name: "Solomon",
      abilities: [{ name: "Move Piece", icon_url: null, changes: ["Move Piece", "50% → 40%"] }],
      changes: [],
    },
  );
  expect(patchAcceptanceIssues(cleanCanonicalAndNumeric)).toEqual([]);
  const referencedCanonicalEntities = {
    ...acceptanceDetail(
      "[General]\nCharged-Shot, Split_Shot, Rain-of-Arrows, and Superior_Duration remain canonical names.",
      ["Charged-Shot и Rain_of_Arrows изменены; Split Shot и Superior-Duration сохранены."],
    ),
    canonical_entity_names: ["Charged Shot", "Split Shot", "Rain of Arrows", "Superior Duration"],
  };
  expect(patchAcceptanceIssues(referencedCanonicalEntities)).toEqual([]);
  const musicLink = "https://music.example.to/holiday";
  const musicSource = `Holiday music is available at ${musicLink} this winter.`;
  const musicChange = `Праздничная музыка доступна по ссылке ${musicLink} этой зимой.`;
  const musicPatch = acceptanceDetail(musicSource, [musicChange]);
  // The API and the fixture are checked independently, even if a DTO is reused.
  expect(patchAcceptanceIssues(musicPatch)).toEqual([]);
  expect(patchAcceptanceIssues(musicPatch)).toEqual([]);
  const withQuery = "https://music.example.org/listen?from=game%20client#now";
  const maxHost = ["a".repeat(63), "b".repeat(63), "c".repeat(63), "d".repeat(61)].join(".");
  expect(maxHost).toHaveLength(253);
  for (const link of [withQuery, `https://${maxHost}/holiday`]) {
    expect(patchAcceptanceIssues(acceptanceDetail(`Listen at ${link}`, [`Слушайте ${link}`]))).toEqual([]);
  }
  for (const change of [
    `Слушайте now ${musicLink}`,
    `Слушайте ${musicLink} (from Steam)`,
    `Слушайте to ${musicLink}`,
    `Listen online ${musicLink}`,
    musicLink,
    `Слушайте ${musicLink},damage`,
    "Слушайте https://other.example.org/album",
    `Слушайте ${musicLink}?track=1`,
    `Слушайте ${musicLink}#track`,
    `Слушайте ${musicLink} ${musicLink}`,
  ]) {
    expect(patchAcceptanceIssues(acceptanceDetail(musicSource, [change]))).toContain("untranslated_change");
  }
  for (const invalid of [
    "http://music.example.to/holiday",
    "https:/music.example.org/holiday",
    `https://${maxHost}d/holiday`,
    `https://${maxHost}dd/holiday`,
    "https://bad..example.to/holiday",
    "https://user@music.example.to/holiday",
    "https://music.example.to/%zz",
    "https://music.example.to/holiday#now#later",
    "https://music.example.to/holiday,now",
  ]) {
    expect(patchAcceptanceIssues(acceptanceDetail(`Listen ${invalid}`, [`Слушайте ${invalid}`])))
      .toContain("untranslated_change");
  }
  expect(patchAcceptanceIssues(acceptanceDetail(`${musicSource} ${musicLink}`, [musicChange, musicChange])))
    .toEqual([]);
  expect(patchAcceptanceIssues(acceptanceDetail(musicSource, [musicChange, musicChange])))
    .toContain("untranslated_change");
  expect(patchAcceptanceIssues(acceptanceDetail(`${musicLink}/full`, [musicChange])))
    .toContain("untranslated_change");
  expect(patchAcceptanceIssues(acceptanceDetail(musicSource, [`General: [url] Слушайте ${musicLink} [/url] 50%%`])))
    .toEqual(expect.arrayContaining(["steam_markup", "detached_owner_or_header", "duplicated_percent"]));
  const nestedDoormanChange = (
    changes: string[],
    changeReferences?: PlatformPatchSection["change_references"],
    kind: PlatformPatchSection["kind"] = "item",
    canonicalEntityNames: string[] = ["Doorman"],
  ): PlatformPatchDetail => ({
    ...acceptanceDetail(
      "[Items]\nRestorative Locket: nested hero change",
      changes,
      {
        kind,
        title: "Restorative Locket",
        item_name: "Restorative Locket",
        change_references: changeReferences,
      },
    ),
    canonical_entity_names: canonicalEntityNames,
  });
  const referencedNestedDoormanChange = nestedDoormanChange(
    ["Doorman: Заряд больше не восстанавливается"],
    [{ change_index: 0, entities: [{ kind: "hero", name: "The Doorman" }] }],
  );
  expect(patchAcceptanceIssues(referencedNestedDoormanChange)).not.toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(nestedDoormanChange(
    ["The Doorman: Заряд больше не восстанавливается"],
    [{ change_index: 0, entities: [{ kind: "hero", name: "The Doorman" }] }],
    "item",
    ["The Doorman"],
  ))).not.toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(nestedDoormanChange(
    ["Doorman: Заряд больше не восстанавливается"],
  ))).toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(nestedDoormanChange(
    ["Doorman: Заряд больше не восстанавливается"],
    [{ change_index: 1, entities: [{ kind: "hero", name: "The Doorman" }] }],
  ))).toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(nestedDoormanChange(
    ["Doorman: Заряд больше не восстанавливается"],
    [{ change_index: 0, entities: [{ kind: "hero", name: "Solomon" }] }],
  ))).toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(nestedDoormanChange(
    ["Doorman: Заряд больше не восстанавливается"],
    [{ change_index: 0, entities: [{ kind: "hero", name: "The Doorman" }] }],
    "general",
  ))).toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(nestedDoormanChange(
    ["Doorman:"],
    [{ change_index: 0, entities: [{ kind: "hero", name: "The Doorman" }] }],
  ))).toContain("detached_owner_or_header");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nCooldown reduced by 2 seconds\n[Items]",
    ["Перезарядка reduced by 2 seconds"],
  ))).toContain("untranslated_change");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nDamage increased by 10%.\n[Items]",
    ["Damage increased by 10%."],
  ))).toContain("untranslated_change");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nDamage increased; duration reduced\n[Items]",
    ["Урон увеличен, duration снижена"],
  ))).toContain("untranslated_change");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nonly 50% as effective\n[Items]",
    ["На 50% эффективнее"],
  ))).toContain("effectiveness_comparison");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nDamage increased\n[Items]",
    ["Урон увеличен на 50%%"],
  ))).toContain("duplicated_percent");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nMovement increased from 50% to 40%\n[Items]\nItem: Dash speed increased from 50% m/s to 40% m/s",
    ["Скорость снижена с 50% м/с до 40% м/с"],
  ))).toContain("invented_percent_speed_unit");
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\nDash speed reduced from 50 m/s to 40 m/s\n[Items]",
    ["Скорость снижена с 50 м/с до 40 м/с"],
  ))).toEqual([]);
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[General]\n[img src=\"https://example.invalid/icon.png\"][/img]\n[Items]",
    ["[img src=\" \"][/img]", "General"],
  ))).toEqual(expect.arrayContaining(["steam_markup", "detached_owner_or_header"]));
  expect(patchAcceptanceIssues(acceptanceDetail(
    "[Heroes]\nStreet Brawl:\nSolomon: Move Piece - Range increased\n[General]",
    ["Range increased"],
  ))).toEqual(expect.arrayContaining(["missing_street_brawl_owner", "move_piece_owner"]));
  const fixturesWithBlockMetadata = fixtures.map((fixture) => fixture.id === "1848664643342973"
    ? {
      ...fixture,
      sections: fixture.sections.map((section, index) => index === 0
        ? {
          ...section,
          change_headings: [2, 4, 7, 9, 12, 15, 17, 19],
          change_groups: [{ heading_index: 21, description_start: 22, description_end: 26 }],
        }
        : section),
    }
    : fixture);
  const fixturesById = new Map(fixturesWithBlockMetadata.map((fixture) => [fixture.id, fixture]));
  const hotfix = "Хотфикс «Уличная потасовка»:";
  fixturesById.set("synthetic-hotfix", {
    ...acceptanceTemplate!,
    id: "synthetic-hotfix",
    sections: [{
      kind: "general", title: "Общие изменения", hero_name: null,
      changes: [hotfix], abilities: [],
    }, {
      kind: "item", title: "Restorative Locket", hero_name: null,
      changes: ["Лечение: 20 → 30.", "Изменения заряда:  "], change_headings: [1], abilities: [],
    }, {
      kind: "hero", title: "Abrams", hero_name: "Abrams",
      changes: ["Изменены способности:"],
      abilities: [{
        name: "Плечевой удар", icon_url: null,
        changes: ["Новые значения:", "Урон: 90.", "Перезарядка: 15 с."],
        change_lists: [{ start: 1, end: 3, ordered: false }],
      }],
    }],
  });
  fixturesById.set("synthetic-format", {
    ...acceptanceTemplate!,
    id: "synthetic-format",
    title: "Formatting contract",
    sections: [{
      kind: "general",
      title: "Общие изменения",
      hero_name: null,
      changes: ["Emergency Response:", "A plain paragraph.", "First ordered item.", "Second ordered item."],
      change_headings: [0],
      change_lists: [{ start: 2, end: 4, ordered: true }],
      abilities: [],
    }, {
      kind: "hero",
      title: "Formatting Hero",
      hero_name: "Formatting Hero",
      hero_image_url: null,
      changes: [],
      abilities: [{
        name: "Formatting Ability",
        icon_url: null,
        description: "This catalog ability description must not appear in a balance patch.",
        presentation_kind: "replacement",
        changes: ["Ability heading:", "Ability paragraph."],
        change_headings: [0],
      }],
    }],
  });
  const artifactDirectory = process.env.PLATFORM_PATCH_RENDER_ARTIFACT_DIR;
  const alternateNurseImage = "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/nurse-card-alternate.png";
  const missingNurseImage = "https://assets-bucket.deadlock-api.com/assets-api-res/images/heroes/nurse-card-missing.webp";
  const alternateImageBytes = await readFile(path.join(process.cwd(), "public", "assets", "heroes", "Abrams.png"));
  let missingNurseImageRequests = 0;
  let alternateNurseImageRequests = 0;
  let focusHealingNeedlesScreenshot = false;

  await page.route("**/api/v1/content/patches/*", async (route) => {
    const requestId = new URL(route.request().url()).pathname.split("/").at(-1);
    if (requestId === "synthetic-hero-label") {
      const template = fixturesById.get(nurseIntroductionPatchId)!;
      const sourceHero = template.sections.find((section) => section.kind === "hero")!;
      const sections: PlatformPatchSection[] = [
        { ...sourceHero, title: "Nurse Harrow", hero_display_name: "Сестра Хэрроу" },
        { ...sourceHero, title: "Fallback Hero", hero_display_name: "   " },
        { ...sourceHero, title: "Rat King", hero_display_name: " rat king " },
      ];
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        json: { ...template, id: requestId, sections },
      });
      return;
    }
    if (requestId === "synthetic-item-reference") {
      const template = fixturesById.get(nurseIntroductionPatchId)!;
      const reference = {
        kind: "ability" as const,
        name: "Healing Needles",
        display_name: "Лечебные иглы",
        icon_url: referenceImage,
        description: "Восстанавливает здоровье союзника.",
      };
      const section: PlatformPatchSection = {
        kind: "item",
        title: "Restorative Locket",
        hero_name: null,
        item_name: "Restorative Locket",
        item_category: "vitality",
        item_icon_url: null,
        changes: locketReferenceChanges,
        change_groups: locketReferenceGroups,
        change_references: [
          { change_index: 2, entities: [reference, reference] },
          {
            change_index: 8,
            entities: [{
              kind: "item",
              name: "Long Canonical Item Name",
              display_name: "Очень длинное локализованное название предмета для проверки переноса",
              description: "Длинное описание связанного предмета должно переноситься внутри блока и не создавать горизонтальную прокрутку на узком экране.",
            }],
          },
          { change_index: 9, entities: [{
            kind: "hero",
            name: "Fallback Hero",
            display_name: "Локализованный герой",
            description: "Описание героя не должно повторяться в изменениях.",
          }] },
          { change_index: 10, entities: [{ kind: "ability", name: "Follow-up Metadata" }] },
        ],
        abilities: [],
      };
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        json: { ...template, id: requestId, sections: [section] },
      });
      return;
    }
    const fixture = requestId ? fixturesById.get(requestId) : undefined;
    if (!fixture) {
      await route.continue();
      return;
    }
    const renderedFixture = requestId === nurseIntroductionPatchId && focusHealingNeedlesScreenshot
      ? {
        ...fixture,
        sections: fixture.sections
          .filter((section) => section.kind === "hero" && section.hero_name === "Nurse Harrow")
          .map((section) => ({
            ...section,
            abilities: section.abilities.filter((ability) => ability.name === "Healing Needles"),
          })),
      }
      : requestId === nurseIntroductionPatchId
      ? {
        ...fixture,
        sections: fixture.sections.map((section) => (
          section.kind === "hero" && section.hero_name === "Nurse Harrow"
            ? {
              ...section,
              hero_image_url: missingNurseImage,
              hero_image_candidates: [missingNurseImage, alternateNurseImage],
            }
            : section
        )),
      }
      : fixture;
    await route.fulfill({ status: 200, contentType: "application/json", json: renderedFixture });
  });
  // Parsed patch fixtures contain production CDN URLs, but this renderer
  // contract checks layout and image fallback behavior, not CDN availability.
  // Serve the known image host from one checked-in valid image so this suite
  // remains hermetic; the explicit missing/alternate routes below still own
  // the fallback regression.
  await page.route("https://assets-bucket.deadlock-api.com/**", async (route) => {
    expect(route.request().resourceType()).toBe("image");
    await route.fulfill({ status: 200, contentType: "image/png", body: alternateImageBytes });
  });
  await page.route(missingNurseImage, async (route) => {
    missingNurseImageRequests += 1;
    await route.fulfill({ status: 404, contentType: "text/plain", body: "missing primary image" });
  });
  await page.route(alternateNurseImage, async (route) => {
    alternateNurseImageRequests += 1;
    await route.fulfill({ status: 200, contentType: "image/png", body: alternateImageBytes });
  });
  await page.route(referenceImage, async (route) => {
    await route.fulfill({ status: 200, contentType: "image/png", body: alternateImageBytes });
  });

  let capturedCeleste = false;
  let capturedNurse = false;
  let capturedMidBoss = false;
  for (const patchId of patchIds) {
    const fixture = fixturesById.get(patchId);
    expect(fixture).toBeDefined();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/patches/${patchId}`);
    await expect(page.locator(".patch-article")).toBeVisible();
    const sections = page.locator(".patch-section");
    await expect(sections).toHaveCount(fixture!.sections.length);

    for (const [sectionIndex, section] of fixture!.sections.entries()) {
      const sectionCard = sections.nth(sectionIndex);
      await expect(sectionCard.getByRole("heading", { level: 2 })).toHaveText(sectionHeading(section));
      await expect(sectionCard.locator(".patch-hero-canonical-name")).toHaveCount(0);
      if (section.mode_name) {
        await expect(sectionCard.locator(".patch-mode-context")).toHaveText(section.mode_name);
      } else {
        await expect(sectionCard.locator(".patch-mode-context")).toHaveCount(0);
      }
      if (section.kind === "hero" && section.hero_presentation_kind !== "introduction") {
        await expect(sectionCard.locator(".patch-hero-description")).toHaveCount(0);
      }
      expectCleanPatchChanges(section.changes);
      await expectRenderedPatchChangeList(
        sectionCard.locator(":scope > .patch-change-content"),
        section.changes,
        section.change_groups ?? [],
        section.change_headings ?? [],
        section.change_lists ?? [],
      );
      if (patchId === "1848664643342973" && sectionIndex === 0) {
        const changeContent = sectionCard.locator(":scope > .patch-change-content");
        await expect(changeContent.locator(":scope > .patch-change-heading")).toHaveCount(8);
        await expect(changeContent.locator(":scope > .patch-change-paragraph").last())
          .toHaveText(section.changes.at(-1)!);
        const leaderboard = sectionCard.locator(".patch-change-group");
        await expect(leaderboard.locator(":scope > h3")).toHaveText(section.changes[21]);
        await expect(leaderboard.locator(":scope > ul > li")).toHaveCount(4);
        await expect(leaderboard.locator(":scope > ul > li").last())
          .not.toHaveText(section.changes.at(-1)!);
      }

      const abilityCards = sectionCard.locator(".patch-ability");
      await expect(abilityCards).toHaveCount(section.abilities.length);
      for (const [abilityIndex, ability] of section.abilities.entries()) {
        const abilityCard = abilityCards.nth(abilityIndex);
        await expect(abilityCard.getByRole("heading", { level: 3 }))
          .toHaveText(ability.display_name || ability.name);
        const realIconCount = await abilityCard.locator(".patch-ability-icon").count();
        const fallbackCount = await abilityCard.locator(".patch-ability-icon-fallback").count();
        expect(realIconCount + fallbackCount).toBe(1);
        if (ability.icon_url && realIconCount === 1) {
          await expect(abilityCard.locator(".patch-ability-icon")).toHaveAttribute("src", ability.icon_url);
        }
        expectCleanPatchChanges(ability.changes);
        await expectRenderedPatchChangeList(
          abilityCard.locator(":scope > .patch-change-content"),
          ability.changes,
          ability.change_groups ?? [],
          ability.change_headings ?? [],
          ability.change_lists ?? [],
          4,
        );
        if (ability.presentation_kind !== "introduction" && ability.presentation_kind !== "replacement") {
          expect(ability.description ?? "").toBe("");
          expect(ability.stats ?? []).toHaveLength(0);
          expect(ability.stats_pending ?? false).toBe(false);
          await expect(abilityCard.locator(".patch-ability-description, .patch-ability-stats"))
            .toHaveCount(0);
        }
        if (section.kind !== "hero" || section.hero_presentation_kind !== "introduction") {
          await expect(abilityCard.locator(".patch-ability-description")).toHaveCount(0);
        } else if (ability.description?.trim()) {
          await expect(abilityCard.locator(".patch-ability-description")).toHaveText(ability.description);
        }
      }
    }

    if (patchId === nursePatchId) {
      const modeSections = fixture!.sections.filter((section) => section.mode_name === "Street Brawl");
      expect(modeSections.map((section) => section.hero_name)).toEqual([
        "Deadman Danny",
        "Nurse Harrow",
        "Paige",
        "Rat King",
        "Violet",
      ]);
      const modeRows = modeSections.flatMap((section) => [
        ...section.changes,
        ...section.abilities.flatMap((ability) => ability.changes),
      ]);
      expect(modeRows).toHaveLength(13);
      expect(new Set(modeRows).size).toBe(13);
      expect(modeRows.filter((change) => change.includes("Street Brawl:"))).toHaveLength(0);
      const yamato = fixture!.sections.find((section) => section.hero_name === "Yamato");
      expect(yamato?.mode_name).toBeFalsy();
      expect(yamato?.abilities.flatMap((ability) => ability.changes)
        .some((change) => change.includes("Street Brawl:"))).toBe(false);
      expect(fixture!.sections.some((section) => section.changes.includes("Street Brawl:"))).toBe(false);

      const solomonIndex = fixture!.sections.findIndex((section) => section.hero_name === "Solomon");
      expect(solomonIndex).toBeGreaterThanOrEqual(0);
      const solomon = fixture!.sections[solomonIndex];
      const movePieceIndex = solomon.abilities.findIndex((ability) => ability.name === "Move Piece");
      expect(movePieceIndex).toBeGreaterThanOrEqual(0);
      const movePiece = solomon.abilities[movePieceIndex];
      expect(movePiece).toBeDefined();
      expect(movePiece?.icon_url).toBe(
        "https://assets-bucket.deadlock-api.com/assets-api-res/images/abilities/chess/chessmaster_movepiece.png",
      );
      expect(movePiece?.changes).toHaveLength(2);
      const movePieceCard = sections.nth(solomonIndex).locator(".patch-ability").nth(movePieceIndex);
      await movePieceCard.locator(".patch-ability-icon").scrollIntoViewIfNeeded();
      await expect.poll(() => movePieceCard.locator(".patch-ability-icon").evaluate((image) => (
        (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
      ))).toBe(true);
    }

    const celesteIndex = fixture!.sections.findIndex((section) => (
      section.kind === "hero"
      && `${section.hero_name ?? ""} ${section.title}`.toLowerCase().includes("celeste")
    ));
    if (celesteIndex >= 0) {
      const celeste = sections.nth(celesteIndex);
      await expect(celeste.getByRole("heading", { level: 2 }))
        .toHaveText(sectionHeading(fixture!.sections[celesteIndex]!));
      await celeste.locator(".patch-ability").first().scrollIntoViewIfNeeded();
      await expect.poll(() => celeste.locator(".patch-ability-icon").first().evaluate((image) => (
        (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
      ))).toBe(true);
      await savePatchCardScreenshot(
        celeste.locator(".patch-ability").first(),
        "patch-render-celeste-ability-mobile.png",
        artifactDirectory,
      );
      capturedCeleste = true;
    }

    const nurseIndex = fixture!.sections.findIndex((section) => (
      section.kind === "hero"
      && !section.mode_name
      && `${section.hero_name ?? ""} ${section.title}`.toLowerCase().includes("nurse")
    ));
    if (nurseIndex >= 0) {
      const nurse = fixture!.sections[nurseIndex];
      const nurseCard = sections.nth(nurseIndex);
      const generalRows = page.locator(".general-patch-section .patch-change-content > *");
      await expect(generalRows.getByText(/(?:Nurse|Медсестра)\s*:/iu)).toHaveCount(0);
      const abilityNames = nurse.abilities.map((ability) => ability.display_name || ability.name);
      if (patchId === nursePatchId) {
        expect(nurse.abilities).toHaveLength(4);
        expect(nurse.hero_presentation_kind).toBe("balance");
        expect(nurse.hero_image_url).toBeTruthy();
        await nurseCard.locator(".patch-hero-image").scrollIntoViewIfNeeded();
        await expect.poll(() => nurseCard.locator(".patch-hero-image").evaluate((image) => (
          (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
        ))).toBe(true);
        expect(nurse.abilities.every((ability) => ability.presentation_kind === "balance")).toBe(true);
        expect(nurse.abilities.map((ability) => ability.changes.length)).toEqual([3, 1, 3, 3]);
        expect(nurse.abilities.every((ability) => !ability.description && !(ability.stats?.length))).toBe(true);
        expect(abilityNames).toEqual(expect.arrayContaining([
          expect.stringMatching(/Wretched Vapors|Гнусные пары/i),
          expect.stringMatching(/Healing Needles|Лечебные иглы/i),
        ]));
        const modeNurse = fixture!.sections.find((section) => (
          section.hero_name === "Nurse Harrow" && section.mode_name === "Street Brawl"
        ));
        expect(modeNurse?.abilities.map((ability) => [ability.name, ability.changes.length]))
          .toEqual([["Leech Therapy", 1], ["Lurking Terrors", 2]]);
        await nurseCard.locator(".patch-ability-icon").first().scrollIntoViewIfNeeded();
        await expect.poll(() => nurseCard.locator(".patch-ability-icon").first().evaluate((image) => (
          (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
        ))).toBe(true);
        await savePatchCardScreenshot(nurseCard, "patch-render-nurse-card-mobile.png", artifactDirectory);
        capturedNurse = true;
      } else if (patchId === nurseIntroductionPatchId) {
        expect(nurse.abilities).toHaveLength(4);
        expect(nurse.hero_presentation_kind).toBe("introduction");
        expect(nurse.hero_image_url).toBeTruthy();
        await nurseCard.locator(".patch-hero-image").scrollIntoViewIfNeeded();
        await expect.poll(() => nurseCard.locator(".patch-hero-image").evaluate((image) => (
          (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
        ))).toBe(true);
        await expect(nurseCard.locator(".patch-hero-image")).toHaveAttribute("src", alternateNurseImage);
        expect(missingNurseImageRequests).toBe(1);
        expect(alternateNurseImageRequests).toBe(1);
        expect(nurse.abilities.every((ability) => ability.presentation_kind === "introduction")).toBe(true);
        expect(nurse.abilities.every((ability) => Boolean(ability.description?.trim()))).toBe(true);
        expect(nurse.abilities.some((ability) => ability.stats_pending)).toBe(false);
        for (const [abilityIndex, sourceAbility] of nurse.abilities.entries()) {
          const statRows = sourceAbility.stats ?? [];
          expect(statRows.every((stat) => (
            Boolean(stat.identity)
            && Boolean(stat.type)
            && Boolean(stat.unit)
            && stat.tier !== undefined
          ))).toBe(true);
          const abilityCard = nurseCard.locator(".patch-ability").nth(abilityIndex);
          const sourceBaseStats = statRows.filter((stat) => stat.tier == null);
          await expectSemanticStatRows(
            abilityCard.locator('dl[data-stat-layout="base"]'),
            sourceBaseStats,
          );
          const sourceTiers = new Map<number, PlatformPatchAbilityStat[]>();
          for (const stat of statRows) {
            if (stat.tier == null) continue;
            const tierStats = sourceTiers.get(stat.tier) ?? [];
            tierStats.push(stat);
            sourceTiers.set(stat.tier, tierStats);
          }
          const renderedTiers = abilityCard.locator(".patch-ability-tier");
          await expect(renderedTiers).toHaveCount(sourceTiers.size);
          for (const [tier, tierStats] of sourceTiers) {
            const sourceTierCard = abilityCard.locator(`.patch-ability-tier[data-tier="${tier}"]`);
            await expect(sourceTierCard.locator("h5")).toHaveText(`T${tier}`);
            await expectSemanticStatRows(sourceTierCard.locator('dl[data-stat-layout="tier"]'), tierStats);
          }
          const abilityIcon = abilityCard.locator(".patch-ability-icon");
          await abilityIcon.scrollIntoViewIfNeeded();
          await expect.poll(() => abilityIcon.evaluate((image) => (
            (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
          ))).toBe(true);
        }
        const needleIndex = nurse.abilities.findIndex((ability) => ability.name === "Healing Needles");
        expect(needleIndex).toBeGreaterThanOrEqual(0);
        const needle = nurse.abilities[needleIndex];
        const needleStats = needle?.stats ?? [];
        const baseHealing = needleStats.find((stat) => stat.identity === "heal_regen" && stat.tier == null);
        expect(baseHealing?.scaling?.coefficient).toBe("0.24");
        expect(baseHealing?.value).toMatch(/22.*0,24.*Спиритическая мощь/u);
        expect(needleStats.some((stat) => /-1(?:[,.]0)?\s*(?:с\.|сек\.?)/iu.test(stat.value))).toBe(false);
        expect(needleStats.filter((stat) => stat.tier === 1)).toHaveLength(1);
        expect(needleStats.filter((stat) => stat.tier === 2)).toHaveLength(2);
        expect(needleStats.filter((stat) => stat.tier === 3)).toHaveLength(2);
        const tierThreeScale = needleStats.find((stat) => stat.tier === 3 && stat.unit === "coefficient");
        expect(tierThreeScale?.identity).toBe("heal_regen");
        expect(tierThreeScale?.upgrade_type).toBe("add_to_scale");
        expect(tierThreeScale?.value).toBe("+0,4");
        const needleCard = nurseCard.locator(".patch-ability").nth(needleIndex);
        await expect(needleCard.getByRole("heading", { level: 3 })).toHaveText("Лечебные иглы");
        await savePatchCardScreenshot(needleCard, "patch-render-healing-needles-mobile.png", artifactDirectory);
        await savePatchCardScreenshot(nurseCard, "patch-render-nurse-intro-mobile.png", artifactDirectory);
      }
    }

    const midBossIndex = fixture!.sections.findIndex((section) => section.objective_key === "mid_boss");
    if (midBossIndex >= 0) {
      const midBoss = sections.nth(midBossIndex);
      await expect(midBoss.getByRole("heading", { level: 2 })).toHaveText("Mid Boss");
      const midBossIcon = midBoss.locator(".patch-objective-image");
      await midBossIcon.scrollIntoViewIfNeeded();
      await expect.poll(() => midBossIcon.evaluate((image) => (
        (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
      ))).toBe(true);
      await savePatchCardScreenshot(midBoss, "patch-render-mid-boss-mobile.png", artifactDirectory);
      capturedMidBoss = true;
    }

    await expectNoHorizontalOverflow(page);
    await expectUnframedPatch(page.locator(".patch-article"));
    const mobileMain = await page.locator("main.patch-page-main").boundingBox();
    const mobileArticle = await page.locator(".patch-article").boundingBox();
    expect(mobileMain).not.toBeNull();
    expect(mobileArticle).not.toBeNull();
    expect(mobileArticle!.x).toBeGreaterThanOrEqual(mobileMain!.x - 1);
    expect(mobileArticle!.x + mobileArticle!.width).toBeLessThanOrEqual(mobileMain!.x + mobileMain!.width + 1);

    await page.setViewportSize({ width: 1440, height: 1000 });
    await expectNoHorizontalOverflow(page);
    await expectUnframedPatch(page.locator(".patch-article"));
    const desktopMain = await page.locator("main.patch-page-main").boundingBox();
    const desktopArticle = await page.locator(".patch-article").boundingBox();
    expect(desktopMain).not.toBeNull();
    expect(desktopArticle).not.toBeNull();
    expect(desktopArticle!.x).toBeGreaterThanOrEqual(desktopMain!.x - 1);
    expect(desktopArticle!.x + desktopArticle!.width).toBeLessThanOrEqual(desktopMain!.x + desktopMain!.width + 1);
  }

  if (artifactDirectory) {
    focusHealingNeedlesScreenshot = true;
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/patches/${nurseIntroductionPatchId}`);
    const focusedNurse = page.locator(".patch-section").first();
    const focusedAbility = focusedNurse.locator(".patch-ability").first();
    await expect(focusedNurse.getByRole("heading", { level: 2 })).toHaveText("Nurse Harrow");
    await expect(focusedAbility.getByRole("heading", { level: 3 })).toHaveText("Лечебные иглы");
    for (const image of [focusedNurse.locator(".patch-hero-image"), focusedAbility.locator(".patch-ability-icon")]) {
      await image.scrollIntoViewIfNeeded();
      await expect.poll(() => image.evaluate((element) => (
        (element as HTMLImageElement).complete && (element as HTMLImageElement).naturalWidth > 0
      ))).toBe(true);
    }
    await expectNoHorizontalOverflow(page);
    const mobileHeader = await focusedNurse.locator(".patch-section-header").boundingBox();
    const mobileBiography = await focusedNurse.locator(".patch-hero-description").boundingBox();
    expect(mobileHeader).not.toBeNull();
    expect(mobileBiography).not.toBeNull();
    expect(mobileBiography!.width).toBeGreaterThan(mobileHeader!.width * 0.9);
    const mobileColumns = await focusedAbility.locator('dl[data-stat-layout="base"]').evaluate((element) => (
      getComputedStyle(element).gridTemplateColumns.split(" ").length
    ));
    const mobileTierColumns = await focusedAbility.locator(".patch-ability-tier-rail").evaluate((element) => (
      getComputedStyle(element).gridTemplateColumns.split(" ").length
    ));
    expect(mobileColumns).toBe(1);
    expect(mobileTierColumns).toBe(1);
    const longTierLabel = focusedAbility.locator('.patch-ability-tier[data-tier="3"] .patch-ability-stat').last().locator("dt");
    const longTierRowLocator = longTierLabel.locator("xpath=..");
    const longTierRow = await longTierRowLocator.boundingBox();
    const longTierLabelBox = await longTierLabel.boundingBox();
    const longTierValue = await longTierRowLocator.locator("dd").boundingBox();
    expect(longTierRow).not.toBeNull();
    expect(longTierLabelBox).not.toBeNull();
    expect(longTierValue).not.toBeNull();
    expect(longTierLabelBox!.width).toBeGreaterThan(longTierRow!.width * 0.9);
    expect(longTierValue!.y).toBeGreaterThanOrEqual(longTierLabelBox!.y + longTierLabelBox!.height - 1);
    await expectStatLabelsKeepWords(focusedAbility);
    await savePatchCardScreenshot(focusedNurse, "healing-needles-mobile.png", artifactDirectory);

    await page.setViewportSize({ width: 320, height: 800 });
    await expectNoHorizontalOverflow(page);
    await expectStatLabelsKeepWords(focusedAbility);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await expectNoHorizontalOverflow(page);
    const desktopColumns = await focusedAbility.locator('dl[data-stat-layout="base"]').evaluate((element) => (
      getComputedStyle(element).gridTemplateColumns.split(" ").length
    ));
    const desktopTierColumns = await focusedAbility.locator(".patch-ability-tier-rail").evaluate((element) => (
      getComputedStyle(element).gridTemplateColumns.split(" ").length
    ));
    expect(desktopColumns).toBe(4);
    expect(desktopTierColumns).toBe(3);
    await savePatchCardScreenshot(focusedNurse, "healing-needles-desktop.png", artifactDirectory);
  }

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/patches/synthetic-hero-label");
  const syntheticHeroSections = page.locator(".hero-patch-section");
  await expect(syntheticHeroSections).toHaveCount(3);
  await expect(syntheticHeroSections.nth(0).getByRole("heading", { level: 2 }))
    .toHaveText("Nurse Harrow");
  await expect(syntheticHeroSections.nth(0).locator(".patch-hero-canonical-name")).toHaveCount(0);
  await expect(syntheticHeroSections.nth(1).getByRole("heading", { level: 2 }))
    .toHaveText("Fallback Hero");
  await expect(syntheticHeroSections.nth(1).locator(".patch-hero-canonical-name")).toHaveCount(0);
  await expect(syntheticHeroSections.nth(2).getByRole("heading", { level: 2 }))
    .toHaveText("Rat King");
  await expect(syntheticHeroSections.nth(2).locator(".patch-hero-canonical-name")).toHaveCount(0);
  await expect(syntheticHeroSections.locator(".patch-hero-canonical-name")).toHaveCount(0);
  await expectNoHorizontalOverflow(page);
  await savePatchCardScreenshot(syntheticHeroSections.nth(0), "hero-russian-mobile.png", artifactDirectory);

  await page.goto("/patches/synthetic-item-reference");
  const locketSection = page.locator(".item-patch-section");
  await expect(locketSection.getByRole("heading", { level: 2 })).toHaveText("Restorative Locket");
  const locketChanges = locketSection.locator(":scope > .patch-change-content");
  await expect(locketChanges.locator(":scope > .patch-change-group > .patch-change-heading"))
    .toHaveText("Restorative Locket was reworked.");
  const locketRows = locketChanges.locator(":scope > .patch-change-group > .patch-change-group-list > li");
  await expect(locketRows).toHaveCount(9);
  await expectRenderedPatchChangeList(locketChanges, locketReferenceChanges, locketReferenceGroups);
  const renderedSourceRows = await locketRows.evaluateAll((rows) => rows.map((row) => {
    const sourceText = row.cloneNode(true) as HTMLElement;
    sourceText.querySelectorAll(".patch-change-references").forEach((reference) => reference.remove());
    return sourceText.textContent?.trim() ?? "";
  }));
  expect(renderedSourceRows).toEqual([
    "Healing cooldown reduced.",
    "The item now references Healing Needles.",
    "Healing duration increased.",
    "The active is easier to use.",
    "Bonus health increased.",
    "Cooldown recovery improved.",
    "The effect now stacks once.",
    "Range increased.",
    "The follow-up effect is retained.",
  ]);
  const referencedChildChange = locketRows.nth(1);
  await expect(referencedChildChange).toContainText("The item now references Healing Needles.");
  const healingNeedlesReference = referencedChildChange.locator(
    '.patch-change-reference[data-reference-kind="ability"]',
  );
  await expect(healingNeedlesReference).toHaveCount(1);
  await expect(healingNeedlesReference.locator(".patch-change-reference-name")).toHaveText("Лечебные иглы");
  await expect(healingNeedlesReference.locator(".patch-change-reference-description")).toHaveCount(0);
  const referenceIcon = healingNeedlesReference.locator(".patch-change-reference-icon");
  await expect(referenceIcon).toHaveAttribute("src", referenceImage);
  await expect.poll(() => referenceIcon.evaluate((image) => (
    (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0
  ))).toBe(true);
  const longReferenceRow = locketRows.nth(7);
  await expect(longReferenceRow.locator(".patch-change-reference-name"))
    .toHaveText("Очень длинное локализованное название предмета для проверки переноса");
  await expect(longReferenceRow.locator(".patch-change-reference-description"))
    .toHaveText("Длинное описание связанного предмета должно переноситься внутри блока и не создавать горизонтальную прокрутку на узком экране.");
  await expect(longReferenceRow.locator(".patch-change-reference-icon")).toHaveCount(0);
  const metadataFallbackRow = locketRows.nth(8);
  await expect(metadataFallbackRow.locator(".patch-change-reference-name")).toHaveText("Fallback Hero");
  await expect(metadataFallbackRow.locator(".patch-change-reference-description"))
    .toHaveText("Описание героя не должно повторяться в изменениях.");
  await expect(metadataFallbackRow.locator(".patch-change-reference-icon")).toHaveCount(0);
  await expect(locketChanges.locator(":scope > .patch-change-references .patch-change-reference-name"))
    .toHaveText(["Follow-up Metadata"]);
  await expect(locketChanges.locator(":scope > .patch-change-paragraph"))
    .toHaveText("A later general change remains outside the item list.");
  await expectNoHorizontalOverflow(page);
  await savePatchCardScreenshot(locketSection, "item-reference-mobile.png", artifactDirectory);
  await page.setViewportSize({ width: 320, height: 800 });
  await expectNoHorizontalOverflow(page);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await expectNoHorizontalOverflow(page);
  await savePatchCardScreenshot(locketSection, "item-reference-desktop.png", artifactDirectory);

  await page.goto("/patches/synthetic-hotfix");
  const hotfixChanges = page.locator(".general-patch-section > .patch-change-content");
  await expect(hotfixChanges).toHaveText("Хотфикс «Уличная потасовка»");
  await expectRenderedPatchChangeList(hotfixChanges, [hotfix]);
  await expect(page.locator(".item-patch-section .patch-change-paragraph")).toHaveText("Лечение: 20 → 30.");
  await expect(page.locator(".item-patch-section .patch-change-heading")).toHaveText("Изменения заряда");
  const heroChanges = page.locator(".hero-patch-section > .patch-change-content");
  await expect(heroChanges).toHaveText("Изменены способности:");
  await expectRenderedPatchChangeList(heroChanges, ["Изменены способности:"]);
  await expect(page.locator(".patch-ability .patch-change-paragraph")).toHaveText("Новые значения:");
  await savePatchCardScreenshot(page.locator(".patch-article"), "patch-hotfix-desktop.png", artifactDirectory);
  await page.setViewportSize({ width: 390, height: 844 });
  await expectNoHorizontalOverflow(page);
  await savePatchCardScreenshot(page.locator(".patch-article"), "patch-hotfix-mobile.png", artifactDirectory);

  let releasePatch!: () => void;
  const heldPatch = new Promise<void>((resolve) => { releasePatch = resolve; });
  await page.route("**/api/v1/content/patches/synthetic-format", async (route) => {
    await heldPatch;
    await route.fallback();
  });
  const main = page.locator(".patch-page-main");
  const mainTop = () => main.evaluate((element) => element.getBoundingClientRect().top);
  const pendingPositions = [];
  try {
    await page.goto("/patches/synthetic-format", { waitUntil: "domcontentloaded" });
    await expect(main.getByRole("status", { name: "Загрузка" })).toBeVisible();
    for (const size of [
      { width: 393, height: 844 },
      { width: 820, height: 1100 },
      { width: 1300, height: 900 },
      { width: 1440, height: 1000 },
    ]) {
      await page.setViewportSize(size);
      await expect(page.locator(".hero-subtitle")).toBeVisible();
      await expectNoHorizontalOverflow(page);
      const footerTop = await page.locator(".site-footer").evaluate((element) => element.getBoundingClientRect().top);
      // Chromium paints the footer shadow up to 62px above its border.
      expect(footerTop).toBeGreaterThanOrEqual(size.height + 62);
      if (size.width > 520) pendingPositions.push({ size, top: await mainTop() });
    }
  } finally {
    releasePatch();
  }
  await expect(page.locator(".patch-article")).toBeVisible();
  await expect(main.getByRole("status")).toHaveCount(0);
  for (const { size, top } of pendingPositions) {
    await page.setViewportSize(size);
    expect(Math.abs(await mainTop() - top)).toBeLessThanOrEqual(1);
  }
  await expect(page.locator(".patch-ability-description")).toHaveCount(0);
  const syntheticGeneralSection = page.locator(".patch-section.general-patch-section");
  const syntheticContent = syntheticGeneralSection.locator(":scope > .patch-change-content");
  await expect(syntheticContent.locator(":scope > h3.patch-change-heading"))
    .toHaveText("Emergency Response:");
  await expect(syntheticContent.locator(":scope > p.patch-change-paragraph"))
    .toHaveText("A plain paragraph.");
  await expect(syntheticContent.locator(":scope > ol.patch-source-list > li"))
    .toHaveText(["First ordered item.", "Second ordered item."]);
  await expect(syntheticContent.locator(":scope > ul.patch-source-list")).toHaveCount(0);
  const syntheticAbilityContent = page.locator(".hero-patch-section .patch-ability .patch-change-content");
  await expect(syntheticAbilityContent.locator(":scope > h4.patch-change-heading"))
    .toHaveText("Ability heading:");
  await expect(syntheticAbilityContent.locator(":scope > h3.patch-change-heading")).toHaveCount(0);

  expect(capturedCeleste).toBe(true);
  expect(capturedNurse).toBe(true);
  expect(capturedMidBoss).toBe(true);
});
