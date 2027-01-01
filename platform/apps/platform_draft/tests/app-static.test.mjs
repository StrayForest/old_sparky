import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const appSource = await readFile(new URL("../public/app.js", import.meta.url), "utf8");
const shellSource = await readFile(new URL("../public/index.html", import.meta.url), "utf8");
const stylesSource = await readFile(new URL("../public/styles.css", import.meta.url), "utf8");
const coreSource = await readFile(new URL("../public/draft-core.js", import.meta.url), "utf8");
const workerSource = await readFile(new URL("../worker.js", import.meta.url), "utf8");
const buildSource = await readFile(new URL("../build-assets.mjs", import.meta.url), "utf8");
const createSource = appSource.slice(appSource.indexOf("function renderCreate()"), appSource.indexOf("function resetCreateSequence()"));
const sequenceSource = appSource.slice(appSource.indexOf("function renderSequenceEditor()"), appSource.indexOf("function renderCreate()"));
const activeSource = appSource.slice(appSource.indexOf("function renderRoom()"), appSource.indexOf("function renderTeamPanel("));
const resultsSource = appSource.slice(appSource.indexOf("function renderCompleted()"), appSource.indexOf("function attachRoomEvents("));

test("setup keeps the control order and offers the two room modes without name fields", () => {
  const labels = ["Формат", "Баны на команду", "Таймер хода", "Первый ход"];
  const positions = labels.map((label) => createSource.indexOf(`field("${label}"`));
  assert.ok(positions.every((position) => position >= 0));
  assert.deepEqual([...positions].sort((left, right) => left - right), positions);
  assert.match(coreSource, /TEAM_SIZES = Object\.freeze\(\[6, 4, 2\]\)/u);
  assert.match(createSource, /Настройка драфта/u);
  assert.match(createSource, /data-mode="online"[\s\S]*data-mode="solo"/u);
  assert.doesNotMatch(createSource, /<input|data-team-name|<header/u);
});

test("the shared shell keeps the inline wordmark and labeled site link outside the live draft", () => {
  const header = shellSource.slice(shellSource.indexOf('class="draft-brand"'), shellSource.indexOf('<main id="app"'));
  assert.match(header, /draft-brand__name">OLD SPARKY<\/span>\s*<span class="draft-brand__section">DRAFT<\/span>/u);
  assert.ok(header.includes('<a class="draft-brand__back" href="/">← На Old Sparky</a>'));
  assert.doesNotMatch(header, /<button|<nav|<svg|<img/u);
  assert.match(stylesSource, /\.draft-brand__identity \{[^}]*align-items: baseline/u);
  assert.doesNotMatch(stylesSource, /\.draft-brand\b[^{}]*\{[^}]*display: none/u);
  assert.match(stylesSource, /\.app-shell\s*\{[^}]*width: min\(1544px, 93vw\)[^}]*margin: 0 auto/u);
  assert.doesNotMatch(stylesSource, /(?:#app|\.draft-brand)\s*\{[^}]*\s(?:width|margin|margin-inline|padding-inline):/u);
});

test("setup and lobby select local illustrations by panel shape and preserve their proportions", async () => {
  assert.match(createSource, /class="tower team-/u);
  assert.match(appSource, /class="tower lobby-team team-/u);
  assert.match(stylesSource, /\.tower \{[^}]*container-type: size/u);
  assert.match(stylesSource, /\.tower::before \{[^}]*background: var\(--art\) center \/ cover no-repeat/u);
  assert.match(appSource, /TEAM_NAMES = Object\.freeze\(\{ A: "Frost", B: "Rain" \}\)/u);
  assert.match(appSource, /teamNames: TEAM_NAMES/u);
  assert.match(appSource, /createLocalRoom\(rules, TEAM_NAMES\)/u);
  for (const team of ["frost", "rain"]) {
    for (const suffix of ["", "-portrait", "-square", "-wide"]) {
      const name = `${team}${suffix}.webp`;
      assert.ok(buildSource.includes(`"${name}"`));
      assert.ok(stylesSource.includes(`url("/draft/${name}")`));
      const data = await readFile(new URL(`../public/${name}`, import.meta.url));
      assert.equal(data.toString("ascii", 0, 4), "RIFF");
      assert.equal(data.toString("ascii", 8, 12), "WEBP");
    }
  }
});

test("order editor expands below the strip and supports swapping numbers, resetting and quota-aware cells", () => {
  assert.match(createSource, /turnStrip\(sequence\)[\s\S]*editorOpen \? renderSequenceEditor/u);
  assert.match(sequenceSource, /data-swap=/u);
  assert.match(sequenceSource, /id="reset-order"/u);
  assert.match(sequenceSource, /1 клик - пик, 2 клика - бан/u);
  assert.doesNotMatch(sequenceSource, /Убрать пропуски/u);
  assert.match(sequenceSource, /data-sequence-side="\$\{side\}"/u);
  assert.match(sequenceSource, /\$\{counts\.pick\}\/\$\{selectedTeamSize\}/u);
  assert.match(sequenceSource, /\$\{counts\.ban\}\/\$\{selectedBanCount\}/u);
  assert.match(appSource, /cycleSequenceCell\(customSequence, index, side, \{/u);
  assert.match(appSource, /pickLimit: selectedTeamSize/u);
  assert.match(appSource, /banLimit: selectedBanCount/u);
  assert.match(appSource, /pendingBan = \{ index, side \}/u);
});

test("create showcase markup and styles are removed", () => {
  assert.doesNotMatch(appSource, /preview|Предпросмотр/u);
  assert.doesNotMatch(stylesSource, /preview|Предпросмотр/u);
});

test("first move supports either team and random with finite timers", () => {
  assert.match(createSource, /"first-move", \[\.\.\.SIDES, "random"\]/u);
  assert.doesNotMatch(createSource, /Выкл/u);
  assert.match(createSource, /TIMER_SECONDS, selectedTimer/u);
  assert.doesNotMatch(appSource, /ROOM <strong>/u);
});

test("only captains edit their own name until ready and only the host invites an opponent", () => {
  assert.match(coreSource, /MAX_TEAM_NAME_LENGTH = 15/u);
  assert.match(appSource, /maxlength="\$\{MAX_TEAM_NAME_LENGTH\}"/u);
  assert.match(appSource, /input\.value\.slice\(0, MAX_TEAM_NAME_LENGTH\)/u);
  assert.match(appSource, /isOwn && !ready\[side\]/u);
  assert.match(appSource, /advanceLobbyIntent\(lobbyIntent, room, captainSide\(\)\)/u);
  assert.match(appSource, /captainSide\(\) && connected && socket\?\.readyState === WebSocket\.OPEN/u);
  assert.match(appSource, /ownSide === "A" \? .*id="copy-opponent"/u);
  assert.match(appSource, /#join=\$\{encodeURIComponent\(token\)\}/u);
});

test("stale room state is synchronized without the technical notice", () => {
  assert.doesNotMatch(appSource, /Состояние(?: комнаты)? изменилось[\s\S]*актуальное состояние/u);
  assert.doesNotMatch(workerSource, /Состояние(?: комнаты)? изменилось[\s\S]*актуальное состояние/u);
  assert.match(workerSource, /this\.sendState\(ws, room\);/u);
});

test("active online turn exposes only the public spectator link and highlights the current step", () => {
  assert.match(activeSource, /runtimeMode === "online" \? .*id="copy-watch".*Пригласить зрителей/u);
  assert.doesNotMatch(activeSource, /secondary-button/u);
  assert.doesNotMatch(activeSource, /copy-opponent|data-restart-draft|renderCreate/u);
  assert.ok(appSource.includes('copyText(`${location.origin}/draft/${roomCode}`, "Ссылка зрителя скопирована")'));
  assert.match(activeSource, /turnStrip\(room.rules.sequence, room.currentStep\)/u);
  assert.match(stylesSource, /\.turn-strip \[aria-current\]/u);
});

test("completion shows both rosters and ordered turns, with one return to setup and no result link", () => {
  assert.match(resultsSource, /SIDES.map\(renderTeamPanel\)/u);
  assert.match(resultsSource, /room.rules.sequence.map/u);
  assert.match(resultsSource, /data-restart-draft[\s\S]*Новый драфт[\s\S]*navigate\("\/draft"\)/u);
  assert.doesNotMatch(resultsSource, /copyText|copy-watch|copy-opponent|<a /u);
  assert.doesNotMatch(appSource, /open-result|copy-result|encodeResult|decodeResult|\/draft\/result|#v2\./u);
  assert.doesNotMatch(coreSource, /encodeResult|decodeResult|makeResultPayload/u);
});

test("the final recap reserves portrait columns for incomplete and short rows", () => {
  assert.match(stylesSource, /\.recap \{[^}]*display: grid;[^}]*grid-template-columns: repeat\(auto-fill,/u);
  assert.match(stylesSource, /\.recap \{[^}]*grid-template-columns: repeat\(6, minmax\(0, 1fr\)\)/u);
  assert.doesNotMatch(stylesSource, /\.recap li \{[^}]*\bflex\s*:/u);
});

test("the final two-pick lineups fit whole portraits inside their wider slots", () => {
  assert.match(stylesSource, /\.results \.picks:has\(> \.slot:nth-child\(2\):last-child\) \.slot img \{[^}]*object-fit: contain;/u);
});

test("desktop and portrait share a stable confirmation button, hero search and unscaled portraits", () => {
  assert.equal(activeSource.match(/renderActionBar\(/gu).length, 1);
  assert.match(activeSource, /type="search"/u);
  assert.match(appSource, /confirm.addEventListener\("click", .*confirmAction\(\)/u);
  assert.match(stylesSource, /\.confirm \{ width: 100%; height: 50px;/u);
  assert.match(stylesSource, /max-width: 1050px[\s\S]*\.arena \.roster \{ grid-row: 2;/u);
  assert.doesNotMatch(appSource, /draft-rotate-notice|confirm-action-mobile/u);
  assert.doesNotMatch(stylesSource, /\bscale\(/u);
});

test("hero search only highlights cards in place and leaves used portraits and selections distinct", () => {
  const search = appSource.slice(appSource.indexOf("const highlightMatches"), appSource.indexOf("for (const button of cards)"));
  assert.match(search, /query\.toLowerCase\(\)\.trim\(\)/u);
  assert.match(search, /classList\.toggle\("match", Boolean\(term\) && matches\)/u);
  assert.match(search, /classList\.toggle\("dimmed", !matches\)/u);
  assert.doesNotMatch(search, /hidden|disabled|aria-pressed|innerHTML|\.sort\(/u);
  assert.doesNotMatch(activeSource, /Герои не найдены/u);
  assert.match(stylesSource, /\.hero-card\.dimmed img \{ filter: grayscale\(25%\)[\s\S]*\.hero-card\.used img/u);
  assert.match(stylesSource, /\.hero-card\.match \{ border-color:[\s\S]*\.hero-card\[aria-pressed=true\]/u);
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
  const selectedSummarySource = appSource.slice(appSource.indexOf("function selectedPortrait("), appSource.indexOf("function renderHeroCard("));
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
