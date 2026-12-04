import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const appSource = await readFile(new URL("../public/app.js", import.meta.url), "utf8");
const stylesSource = await readFile(new URL("../public/styles.css", import.meta.url), "utf8");
const coreSource = await readFile(new URL("../public/draft-core.js", import.meta.url), "utf8");
const workerSource = await readFile(new URL("../worker.js", import.meta.url), "utf8");
const buildSource = await readFile(new URL("../build-assets.mjs", import.meta.url), "utf8");
const createSource = appSource.slice(appSource.indexOf("function renderCreate()"), appSource.indexOf("function resetCreateSequence()"));
const sequenceSource = appSource.slice(appSource.indexOf("function renderSequenceEditor()"), appSource.indexOf("function renderCreate()"));
const liveSequenceSource = appSource.slice(appSource.indexOf("function renderLiveSequence()"), appSource.indexOf("function renderActionBar("));

test("create screen keeps the requested control order and default format order", () => {
  const labels = ["Формат", "Баны на команду", "Таймер хода", "Первый ход"];
  const positions = labels.map((label) => createSource.indexOf(`field-title">${label}`));
  assert.ok(positions.every((position) => position >= 0));
  assert.deepEqual([...positions].sort((left, right) => left - right), positions);
  assert.match(coreSource, /TEAM_SIZES = Object\.freeze\(\[6, 4, 2\]\)/u);
  assert.doesNotMatch(createSource, /id="team-[ab]"/u);
});

test("sequence editor has unlabeled two-row cells with a three-state interaction", () => {
  assert.doesNotMatch(sequenceSource, /Команда [12]/u);
  assert.match(sequenceSource, /data-sequence-side="\$\{side\}"/u);
  assert.match(appSource, /cycleSequenceCell\(customSequence, index, side, \{/u);
  assert.match(appSource, /pickLimit: selectedTeamSize/u);
  assert.match(appSource, /banLimit: selectedBanCount/u);
  assert.doesNotMatch(sequenceSource, /Серые ячейки/u);
});

test("create sequence shows pick and ban quotas after each editable row", () => {
  assert.match(sequenceSource, /renderCreateSequenceCounters\(side\)/u);
  assert.match(sequenceSource, /sequence-counter--pick/u);
  assert.match(sequenceSource, /sequence-counter--ban/u);
  assert.match(sequenceSource, /\$\{counts\.pick\}\/\$\{selectedTeamSize\}/u);
  assert.match(sequenceSource, /\$\{counts\.ban\}\/\$\{selectedBanCount\}/u);
  assert.match(stylesSource, /\.sequence-track--editable \{\s*grid-template-columns: repeat\(var\(--sequence-length\), 32px\) 42px 42px;/u);
});

test("create showcase markup and styles are removed", () => {
  assert.doesNotMatch(appSource, /preview|Предпросмотр/u);
  assert.doesNotMatch(stylesSource, /preview|Предпросмотр/u);
});

test("draft controls use team A/B labels and finite timers", () => {
  assert.match(createSource, /data-first-move="A"[^>]*>\$\{teamLabel\("A"\)\}<\/button>/u);
  assert.match(createSource, /data-first-move="B"[^>]*>\$\{teamLabel\("B"\)\}<\/button>/u);
  assert.doesNotMatch(createSource, /Выкл/u);
  assert.match(appSource, /sequence-editor--live/u);
  assert.doesNotMatch(appSource, /ROOM <strong>/u);
});

test("team names are limited to 15 characters and ready controls stay stable", () => {
  assert.match(coreSource, /MAX_TEAM_NAME_LENGTH = 15/u);
  assert.match(appSource, /maxlength="\$\{MAX_TEAM_NAME_LENGTH\}"/u);
  assert.match(appSource, /input\.value\.slice\(0, MAX_TEAM_NAME_LENGTH\)/u);
  assert.doesNotMatch(appSource, /maxlength="40"|slice\(0, 40\)/u);
  assert.match(appSource, /isOwn && !ready\[side\]/u);
  assert.match(appSource, /ready\[side\] \? "disabled" : ""/u);
  assert.match(stylesSource, /\.lobby-team__footer \{[\s\S]*min-height: 48px;/u);
});

test("stale room state is synchronized without the technical notice", () => {
  assert.doesNotMatch(appSource, /Состояние(?: комнаты)? изменилось[\s\S]*актуальное состояние/u);
  assert.doesNotMatch(workerSource, /Состояние(?: комнаты)? изменилось[\s\S]*актуальное состояние/u);
  assert.match(workerSource, /this\.sendState\(ws, room\);/u);
});

test("live sequence frames the active column without quota counters", () => {
  assert.doesNotMatch(liveSequenceSource, /sequence-counter/u);
  assert.doesNotMatch(appSource, /slot-counter/u);
  assert.match(stylesSource, /\.sequence-track--a \.sequence-editor-step--live\.current/u);
  assert.match(stylesSource, /\.sequence-track--b \.sequence-editor-step--live\.current/u);
  assert.match(stylesSource, /\.sequence-editor-step\.ban > span/u);
  assert.match(stylesSource, /\.sequence-editor-step \{[\s\S]*padding: 0;/u);
  assert.match(stylesSource, /\.sequence-counter--pick \{\s*color: var\(--secondary\);/u);
  assert.match(stylesSource, /background: linear-gradient\(135deg, var\(--primary-deep\), var\(--primary\)\)/u);
});

test("stateless result routes and link controls are removed", () => {
  assert.doesNotMatch(appSource, /open-result|copy-result|encodeResult|decodeResult|\/draft\/result|#v2\./u);
  assert.doesNotMatch(coreSource, /encodeResult|decodeResult|makeResultPayload/u);
});

test("mobile draft has a rotate prompt and a dedicated side action control", () => {
  assert.match(appSource, /draft-rotate-notice/u);
  assert.doesNotMatch(appSource, /В горизонтальном режиме поле героев/u);
  assert.doesNotMatch(appSource, /lobby-help|Отправь ссылку сопернику/u);
  assert.doesNotMatch(appSource, /data-new-draft|mobile-new-draft|lobby-actions/u);
  assert.match(appSource, /data-restart-draft/u);
  assert.match(appSource, /confirm-action-mobile/u);
  assert.match(appSource, /data-confirm-action/u);
  assert.match(appSource, /team-side__short/u);
  assert.match(appSource, /mini-hero mini-hero--\$\{kind\}/u);
  assert.match(appSource, /empty-slot empty-slot--\$\{kind\}/u);
  assert.doesNotMatch(appSource, /hero-search/u);
  assert.match(appSource, /renderActionBar\(selectedHero, step, canAct, "mobile-side"\)/u);
  assert.match(stylesSource, /max-width: 1024px\) and \(orientation: landscape\)/u);
  assert.match(stylesSource, /\.lobby-title \{\s*flex-direction: column;/u);
  assert.match(stylesSource, /\.hero-panel \.action-bar--mobile-side/u);
  assert.match(stylesSource, /grid-template-columns: repeat\(auto-fill, minmax\(clamp\(40px, 8vw, 88px\), 1fr\)\)/u);
  assert.match(stylesSource, /\.room-view \.sequence-editor--live/u);
  assert.match(stylesSource, /max-width: 820px\) and \(orientation: portrait\)[\s\S]*?\.room-view \.sequence-editor--live \{\s*display: none;/u);
});

test("solo and online screens use the refreshed or room-pinned hero roster", () => {
  assert.match(appSource, /fetch\("\/draft\/api\/heroes"/u);
  assert.match(appSource, /room\.heroes = availableHeroes/u);
  assert.match(appSource, /currentRoomHeroes\(\)/u);
  assert.match(appSource, /roomHeroes\.map\(\(hero\) => renderHeroCard/u);
  assert.match(appSource, /applyLocalTimeout\(room, currentRoomHeroes\(\)\.map/u);
  assert.match(workerSource, /heroes: normalizeHeroRoster\(room\.heroRoster\) \|\| fallbackHeroRoster\(\)/u);
});

test("release builds bind hero CDN URLs to the generated content digest", () => {
  assert.match(buildSource, /DRAFT_HERO_ASSET_VERSION/u);
  assert.match(buildSource, /\[0-9a-f\]\{64\}/u);
  assert.match(buildSource, /source\.replace\(heroBase, heroBase\.replace/u);
  assert.ok(workerSource.includes("/draft\\/heroes\\/(?:v1|[0-9a-f]{64})"));
  assert.ok(appSource.includes("/draft\\/heroes\\/(?:v1|[0-9a-f]{64})"));
  assert.match(workerSource, /GAME_ASSETS_URL/u);
});

test("hero images preserve ordered alternatives and stop after the placeholder", () => {
  const miniHeroSource = appSource.slice(appSource.indexOf("function renderMiniHero("), appSource.indexOf("function renderEmptySlot("));
  const heroCardSource = appSource.slice(appSource.indexOf("function renderHeroCard("), appSource.indexOf("function heroUsageState("));
  const selectedSummarySource = appSource.slice(appSource.indexOf("function renderActionBar("), appSource.indexOf("function renderCompletedActions("));
  const fallbackSource = appSource.slice(appSource.indexOf("function draftHeroImageAttributes("), appSource.indexOf("function findRoomHero("));
  const imageHandlerSource = appSource.slice(appSource.indexOf("function attachImageFallbacks("), appSource.indexOf("function navigate("));

  assert.match(miniHeroSource, /draftHeroImageAttributes\(hero\)/u);
  assert.match(heroCardSource, /draftHeroImageAttributes\(hero\)/u);
  assert.match(selectedSummarySource, /draftHeroImageAttributes\(selectedHero\)/u);
  assert.match(fallbackSource, /\.\.\.remoteCandidates/u);
  assert.match(fallbackSource, /remoteCandidates\.length \? \[\] : \[apiHero\]/u);
  assert.match(fallbackSource, /\/assets\/heroes\/placeholder\.svg/u);
  assert.match(imageHandlerSource, /img\[data-draft-hero-candidates\]/u);
  assert.match(imageHandlerSource, /sourceIndex >= 0 && nextIndex < candidates\.length/u);
  assert.match(imageHandlerSource, /image\.style\.visibility = "hidden"/u);
  assert.doesNotMatch(imageHandlerSource, /\{\s*once:\s*true\s*\}/u);
});
