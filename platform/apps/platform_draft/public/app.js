import { HEROES, HERO_BY_ID } from "./heroes.js";
import {
  BAN_COUNTS,
  DEFAULT_CUSTOM_RULES,
  MAX_BANS_PER_TEAM,
  MAX_TEAM_NAME_LENGTH,
  TEAM_SIZES,
  TIMER_SECONDS,
  applyLocalAction,
  applyLocalTimeout,
  buildRules,
  countSequenceActions,
  cycleSequenceCell,
  createDefaultSequence,
  createLocalRoom,
  currentStep
} from "./draft-core.js";

const app = document.querySelector("#app");
const SOLO_KEY = "oldsparky:draft:solo";
const SEAT_KEY_PREFIX = "oldsparky:draft:seat:";
const INVITE_KEY_PREFIX = "oldsparky:draft:invite:";
const COPY_ICON = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 9.5A2.5 2.5 0 0 1 11.5 7h6A2.5 2.5 0 0 1 20 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-6A2.5 2.5 0 0 1 9 17.5z"/><path d="M15 7V6.5A2.5 2.5 0 0 0 12.5 4h-6A2.5 2.5 0 0 0 4 6.5v8A2.5 2.5 0 0 0 6.5 17H9"/></svg>`;
const TEAM_NAMES = Object.freeze({ A: "Frost", B: "Rain" });
const SIDES = ["A", "B"];
const ICONS = {
  A: "M12 2v20M3.3 7l17.4 10M3.3 17 20.7 7M9 4l3 3 3-3M9 20l3-3 3 3M3.5 10.5 7.6 9.4 6.5 5.3M17.5 18.7l-1.1-4.1 4.1-1.1M6.5 18.7l1.1-4.1-4.1-1.1M20.5 10.5l-4.1-1.1 1.1-4.1",
  B: "M2 13a10 10 0 0 1 20 0c-1.6-1.8-4.4-1.8-6 0-2-2-6-2-8 0-1.6-1.8-4.4-1.8-6 0ZM12 3V1m0 11v7a2.5 2.5 0 0 1-5 0",
  pick: "m5 12 4 4L19 6",
  ban: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM6 6l12 12",
  solo: "M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM5 21v-2a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v2",
  team: "M13 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM2 21v-2a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v2M17 4a4 4 0 0 1 0 8m1 3a5 5 0 0 1 4 5v1",
  timer: "M20 14a8 8 0 1 1-16 0 8 8 0 1 1 16 0ZM10 2h4m-2 0v4m0 8 3-3m3-3 2-2",
  first: "M5 22V4c6-5 9 5 16 0v10c-7 5-10-5-16 0",
  order: "m2 7 10-5 10 5-10 5L2 7Zm0 5 10 5 10-5M2 17l10 5 10-5",
  edit: "M4 16 17 3l4 4L8 20l-5 1 1-5Zm10-10 4 4",
  reset: "M3 11a9 9 0 1 1 2 7M3 5v6h6",
  next: "M3 12h18m-7-7 7 7-7 7",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6",
  plus: "M5 12h14M12 5v14",
  random: "M3 6h3c6 0 6 12 12 12h3m-3-3 3 3-3 3M3 18h3q2 0 4-3m4-6q2-3 4-3h3m-3-3 3 3-3 3"
};

function icon(name) {
  return `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICONS[name]}"/></svg>`;
}

function teamBadge(side) {
  return `<span class="badge team-${side}">${icon(side)}</span>`;
}

function teamName(side) {
  return escapeHtml(room?.teamNames[side] || TEAM_NAMES[side]);
}

let editorOpen = false;
let swapIndex = null;
let pendingBan = null;
let query = "";
let nameDraft = null;
let renameInFlight = false;
let readyAfterRename = false;

let createMode = "online";
let selectedTeamSize = DEFAULT_CUSTOM_RULES.teamSize;
let selectedBanCount = DEFAULT_CUSTOM_RULES.banCount;
let selectedTimer = 30;
let selectedFirstMove = "A";
let customSequence = createEditorSequence(createDefaultSequence(selectedTeamSize, selectedBanCount, selectedFirstMove));
let room = null;
let selectedHeroId = null;
let runtimeMode = null;
let roomCode = null;
let seat = { role: "spectator", token: null };
let socket = null;
let connected = false;
let reconnectAttempt = 0;
let reconnectHandle = null;
let timerHandle = null;
let deadlineSentVersion = null;
let lastError = "";
let heroCatalog = [...HEROES];
let heroCatalogPromise = null;

window.addEventListener("popstate", () => route());
window.addEventListener("beforeunload", () => closeSocket());

route();

function route() {
  stopTimer();
  closeSocket();
  selectedHeroId = null;
  query = "";
  nameDraft = null;
  readyAfterRename = false;
  renameInFlight = false;
  lastError = "";

  const path = normalizePath(location.pathname);
  if (path === "/draft" || path === "/draft/") {
    runtimeMode = null;
    room = null;
    renderCreate();
    void loadHeroCatalog();
    return;
  }
  if (path === "/draft/solo") {
    runtimeMode = "solo";
    roomCode = "solo";
    const stored = readJson(sessionStorage.getItem(SOLO_KEY));
    if (!stored) {
      navigate("/draft");
      return;
    }
    room = stored;
    seat = { role: "solo", token: null };
    if (!Array.isArray(room.heroes) || !room.heroes.length) room.heroes = [...heroCatalog];
    renderRoom();
    startTimer();
    const currentRoom = room;
    void loadHeroCatalog().then((heroes) => {
      if (runtimeMode !== "solo" || room !== currentRoom || !room || stored.heroes?.length) return;
      room.heroes = heroes;
      sessionStorage.setItem(SOLO_KEY, JSON.stringify(room));
      renderRoom();
      startTimer();
    });
    return;
  }
  const match = path.match(/^\/draft\/(?!result\/?$)([A-Za-z0-9_-]{6,32})\/?$/u);
  if (match) {
    runtimeMode = "online";
    roomCode = match[1];
    room = null;
    seat = recoverSeat(roomCode);
    renderLoadingRoom();
    connectRoom();
    return;
  }
  renderNotFound();
}

function currentCustomRules() {
  return {
    teamSize: selectedTeamSize,
    banCount: selectedBanCount,
    sequence: compactCreateSequence()
  };
}

function createEditorSequence(sequence) {
  const slotCount = selectedTeamSize * 2 + MAX_BANS_PER_TEAM * 2;
  return [...sequence, ...Array.from({ length: Math.max(0, slotCount - sequence.length) }, () => null)];
}

function compactCreateSequence() {
  const firstEmptyIndex = customSequence.findIndex((step) => !step);
  if (firstEmptyIndex >= 0 && customSequence.slice(firstEmptyIndex).some(Boolean)) {
    throw new Error("Заполните последовательность без пропусков между шагами");
  }
  return customSequence.filter(Boolean).map(({ action, side }) => ({ action, side }));
}

function turnStrip(sequence, current = -1) {
  const turns = sequence.map((step, index) => {
    if (!step) return '<span class="gap" title="Пропуск">–</span>';
    const label = `${index + 1}. ${teamName(step.side)} · ${step.action === "pick" ? "Пик" : "Бан"}`;
    return `<span class="team-${step.side} ${index < current ? "past" : ""}" title="${label}" role="img"
      aria-label="${label}" ${index === current ? 'aria-current="step"' : ""}>${icon(step.action)}<small>${index + 1}</small></span>`;
  }).join("");
  return `<div class="turn-strip" aria-label="Порядок ходов">${turns}</div>`;
}

function renderSequenceEditor() {
  const numbers = customSequence.map((_, index) => `<button type="button" class="order-number" data-swap="${index}"
    aria-pressed="${swapIndex === index}" aria-label="Поменять ход ${index + 1}">${index + 1}</button>`).join("");
  const rows = SIDES.map((side) => {
    const counts = countSequenceActions(customSequence, side);
    const cells = customSequence.map((step, index) => {
      const action = step?.side === side ? step.action : null;
      const label = action ? (action === "pick" ? "Пик" : "Бан") : "Пусто";
      return `<button type="button" class="cell team-${side} ${action || ""} ${swapIndex === index ? "swapping" : ""}"
        data-sequence-index="${index}" data-sequence-side="${side}" aria-label="${teamName(side)}, ход ${index + 1}, ${label}">
        ${action ? icon(action) : "<i></i>"}</button>`;
    }).join("");
    return `<div class="row-count team-${side}"><strong>${teamBadge(side)}${teamName(side)}</strong>
      <span>${icon("pick")} ${counts.pick}/${selectedTeamSize}</span>
      <span>${icon("ban")} ${counts.ban}/${selectedBanCount}</span></div>${cells}`;
  }).join("");
  const hint = swapIndex !== null ? "Выберите второй номер хода для обмена."
    : pendingBan ? "Пики закончились. Нажмите ещё раз для бана." : "1 клик - пик, 2 клика - бан";
  return `<section class="panel padded editor" id="order-editor">
    <div class="heading"><h2>${icon("order")}Порядок ходов</h2>
      <button type="button" id="reset-order">${icon("reset")}Сбросить</button></div>
    <div class="matrix-scroll"><div class="matrix" style="--count:${customSequence.length}">
      <span></span>${numbers}${rows}
    </div></div>
    <p class="hint" role="status">${hint}</p>
  </section>`;
}

function field(title, symbol, key, values, active, label) {
  return `<div class="field"><div class="field-label">${icon(symbol)}<span class="field-title">${title}</span></div>
    <div class="segmented" role="group" aria-label="${title}">
      ${values.map(value => `<button type="button" data-${key}="${value}" class="team-${value}"
        aria-pressed="${value === active}">${label(value)}</button>`).join("")}
    </div></div>`;
}

function renderCreate() {
  const last = customSequence.findLastIndex(Boolean);
  const sequence = customSequence.slice(0, last + 1);
  const length = sequence.filter(Boolean).length;
  const tower = side => `<div class="tower team-${side}"><div>${teamBadge(side)}${teamName(side)}</div></div>`;
  app.innerHTML = `
    <div class="titlebar">
      <h1 aria-label="Драфты. Настройка драфта">Настройка драфта</h1>
      <div class="segmented modes" role="group" aria-label="Режим драфта">
        <button type="button" data-mode="online" aria-pressed="${createMode === "online"}">${icon("team")}Стандарт</button>
        <button type="button" data-mode="solo" aria-pressed="${createMode === "solo"}">${icon("solo")}Соло</button>
      </div>
    </div>
    <section class="matchup">
      ${tower("A")}
      <div class="settings">
        <section class="panel padded fields">
          ${field("Формат", "team", "team-size", TEAM_SIZES, selectedTeamSize, size => `${size}×${size}`)}
          ${field("Баны на команду", "ban", "ban-count", BAN_COUNTS, selectedBanCount, String)}
          ${field("Таймер хода", "timer", "timer", TIMER_SECONDS, selectedTimer, seconds => `${seconds} с`)}
          ${field("Первый ход", "first", "first-move", [...SIDES, "random"], selectedFirstMove,
            side => side === "random" ? icon("random") + "Случайно" : icon(side) + teamName(side))}
        </section>
        <section class="panel padded plan">
          <div class="heading"><h2>${icon("order")}Порядок ходов</h2>
            <button type="button" id="toggle-order" aria-expanded="${editorOpen}">${icon("edit")}${editorOpen ? "Свернуть" : "Изменить"}</button></div>
          ${turnStrip(sequence)}
          <div class="legend">${icon("pick")}Пик ${icon("ban")}Бан <span>${length} ${length === 1 ? "ход" : length >= 2 && length <= 4 ? "хода" : "ходов"}</span></div>
        </section>
        <button id="create-draft" class="primary-button" type="button">${createMode === "online" ? "Создать комнату" : "Начать соло-драфт"}${icon("next")}</button>
      </div>
      ${tower("B")}
    </section>
    <div id="create-error" role="alert"></div>
    ${editorOpen ? renderSequenceEditor() : ""}
  `;

  app.querySelectorAll("button").forEach(button => button.addEventListener("click", () => {
    const { mode, teamSize, banCount, timer, firstMove, sequenceIndex, sequenceSide, swap } = button.dataset;
    const scrollLeft = app.querySelector(".matrix-scroll")?.scrollLeft;
    const buttonIndex = [...app.querySelectorAll("button")].indexOf(button);
    if (button.id === "create-draft") return void createDraft();
    if (sequenceIndex === undefined) pendingBan = null;
    if (button.id === "toggle-order") {
      editorOpen = !editorOpen;
      swapIndex = null;
    } else if (button.id === "reset-order" || teamSize || banCount) {
      if (Number(teamSize) === selectedTeamSize || Number(banCount) === selectedBanCount) return;
      if (teamSize) selectedTeamSize = Number(teamSize);
      if (banCount) selectedBanCount = Number(banCount);
      resetCreateSequence();
    } else if (mode) createMode = mode;
    else if (timer) selectedTimer = Number(timer);
    else if (firstMove) {
      selectedFirstMove = firstMove;
      const first = customSequence.find(Boolean);
      if (first && firstMove !== "random" && first.side !== firstMove) {
        customSequence = customSequence.map(step => step && { ...step, side: step.side === "A" ? "B" : "A" });
      }
    } else {
      if (swap !== undefined) {
        const index = Number(swap);
        if (swapIndex === null) swapIndex = index;
        else {
          [customSequence[swapIndex], customSequence[index]] = [customSequence[index], customSequence[swapIndex]];
          swapIndex = null;
        }
      } else {
        swapIndex = null;
        cycleCreateSequence(Number(sequenceIndex), sequenceSide);
      }
      if (selectedFirstMove !== "random" && customSequence[0]) selectedFirstMove = customSequence[0].side;
    }
    renderCreate();
    const matrix = app.querySelector(".matrix-scroll");
    if (matrix && scrollLeft) matrix.scrollLeft = scrollLeft;
    app.querySelectorAll("button")[buttonIndex]?.focus({ preventScroll: true });
    if (button.id === "toggle-order" && editorOpen) app.querySelector(".editor").scrollIntoView({ block: "nearest" });
  }));
}

function resetCreateSequence() {
  swapIndex = null;
  const firstSide = selectedFirstMove === "B" ? "B" : "A";
  customSequence = createEditorSequence(createDefaultSequence(selectedTeamSize, selectedBanCount, firstSide));
}

function cycleCreateSequence(index, side) {
  const counts = countSequenceActions(customSequence, side);
  const empty = customSequence[index]?.side !== side;
  const armed = pendingBan?.index === index && pendingBan.side === side;
  pendingBan = null;
  if (empty && counts.pick === selectedTeamSize) {
    if (counts.ban === selectedBanCount) {
      showTransientNotice("Лимит ходов команды исчерпан");
      return;
    }
    // A full pick row must not turn a single click into a ban.
    if (!armed) {
      pendingBan = { index, side };
      return;
    }
  }
  customSequence = cycleSequenceCell(customSequence, index, side, {
    pickLimit: selectedTeamSize,
    banLimit: selectedBanCount
  });
}

async function createDraft() {
  const button = app.querySelector("#create-draft");
  const error = app.querySelector("#create-error");
  button.disabled = true;
  error.innerHTML = "";

  try {
    const availableHeroes = await loadHeroCatalog();
    if (!button.isConnected) return;
    const customRules = currentCustomRules();
    const firstMove = resolveLocalFirstSide(selectedFirstMove);
    const rules = buildRules("standard", selectedTimer, { ...customRules, firstSide: firstMove });
    if (createMode === "solo") {
      room = createLocalRoom(rules, TEAM_NAMES);
      room.heroes = availableHeroes;
      sessionStorage.setItem(SOLO_KEY, JSON.stringify(room));
      history.pushState({}, "", "/draft/solo");
      route();
      return;
    }

    const response = await fetch("/draft/api/rooms", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ presetId: "standard", timerSeconds: selectedTimer, firstMove: selectedFirstMove, customRules, teamNames: TEAM_NAMES })
    });
    const payload = await safeJson(response);
    if (!response.ok) {
      throw new Error(payload?.error || "Не удалось создать комнату");
    }
    if (!button.isConnected) return;
    const code = payload.roomCode;
    sessionStorage.setItem(`${SEAT_KEY_PREFIX}${code}`, JSON.stringify({ role: "host", token: payload.hostToken }));
    sessionStorage.setItem(`${INVITE_KEY_PREFIX}${code}`, payload.guestToken);
    history.pushState({}, "", `/draft/${encodeURIComponent(code)}`);
    route();
  } catch (cause) {
    error.innerHTML = `<div class="error-box" style="margin-top:14px">${escapeHtml(errorMessage(cause))}</div>`;
    button.disabled = false;
  }
}

function resolveLocalFirstSide(value) {
  if (value === "B") return "B";
  if (value !== "random") return "A";
  const bytes = new Uint8Array(1);
  crypto.getRandomValues(bytes);
  return bytes[0] % 2 === 0 ? "A" : "B";
}

function loadHeroCatalog() {
  if (heroCatalogPromise) return heroCatalogPromise;
  heroCatalogPromise = (async () => {
    try {
      const response = await fetch("/draft/api/heroes", {
        headers: { accept: "application/json" },
        signal: AbortSignal.timeout(3500)
      });
      if (!response.ok) return heroCatalog;
      const payload = await safeJson(response);
      const heroes = normalizeClientHeroRoster(payload?.heroes);
      if (heroes?.length) heroCatalog = heroes;
    } catch {
      // The bundled roster keeps Draft usable when the game-assets API is down.
    }
    return heroCatalog;
  })().finally(() => {
    heroCatalogPromise = null;
  });
  return heroCatalogPromise;
}

function normalizeClientHeroRoster(value) {
  if (!Array.isArray(value) || value.length < 1 || value.length > 100) return null;
  const heroes = [];
  const seenIds = new Set();
  const seenNames = new Set();
  for (const candidate of value) {
    if (!candidate || typeof candidate.name !== "string" || typeof candidate.id !== "string") return null;
    const name = candidate.name.trim();
    const id = candidate.id.trim().toLocaleLowerCase("en-US");
    const nameKey = name.toLocaleLowerCase("en-US");
    if (!name || name.length > 120 || !/^[a-z0-9]+(?:[_-][a-z0-9]+)*$/u.test(id) || id.length > 80) return null;
    if (seenIds.has(id) || seenNames.has(nameKey)) continue;
    seenIds.add(id);
    seenNames.add(nameKey);
    const fallback = HERO_BY_ID.get(id);
    const image = safeDraftHeroImage(candidate.image, fallback?.image, name);
    const imageCandidates = uniqueDraftHeroImages([
      image,
      ...safeDraftHeroImageCandidates(candidate.imageCandidates),
    ]).slice(0, 4);
    heroes.push({
      id,
      name,
      image: imageCandidates[0] || image,
      imageCandidates,
    });
  }
  return heroes.length ? heroes : null;
}

function safeDraftHeroImage(value, fallback, name) {
  return normalizeSafeDraftHeroImage(value)
    || normalizeSafeDraftHeroImage(fallback)
    || `/api/v1/content/game-assets/heroes/${encodeURIComponent(name)}.png`;
}

function safeDraftHeroImageCandidates(value) {
  if (!Array.isArray(value)) return [];
  return value.slice(0, 4).map(normalizeSafeDraftHeroImage).filter(Boolean);
}

function uniqueDraftHeroImages(candidates) {
  return candidates.filter((candidate, index) => candidate && candidates.indexOf(candidate) === index);
}

function normalizeSafeDraftHeroImage(value) {
  if (typeof value === "string") {
    try {
      const url = new URL(value, location.origin);
      const allowedLocal = url.origin === location.origin
        && url.pathname.startsWith("/api/v1/content/game-assets/heroes/")
        && !url.search && !url.hash;
      const allowedCdn = url.origin === "https://cdn.old-sparky.com"
        && /^\/draft\/heroes\/(?:v1|[0-9a-f]{64})\/[a-z0-9-]+\.webp$/u.test(url.pathname)
        && !url.search && !url.hash;
      if (allowedLocal || allowedCdn) return url.href.startsWith(location.origin)
        ? url.pathname
        : url.href;
    } catch {
      // Ignore invalid source image URLs.
    }
  }
  return null;
}

function renderLoadingRoom() {
  app.innerHTML = '<section class="panel message-panel"><h1>Подключаем драфт…</h1></section>';
}

function captainSide() {
  return seat.role === "host" ? "A" : seat.role === "guest" ? "B" : null;
}

function renderLobby() {
  const editing = document.activeElement?.matches("[data-team-name]");
  const cursor = editing && document.activeElement.selectionStart;
  const ownSide = captainSide();
  const ready = room.ready || {};
  const presence = room.presence || {};
  const lobbyTeam = side => {
    const isOwn = ownSide === side;
    const online = isOwn ? connected : presence[side];
    const label = online ? (isOwn ? "Вы в комнате" : "Игрок подключён") : "Ожидаем игрока";
    const nameControl = isOwn && !ready[side]
      ? `<label class="name-field">${icon("edit")}<input data-team-name="${side}" aria-label="Название команды"
          maxlength="${MAX_TEAM_NAME_LENGTH}" value="${escapeAttr(nameDraft ?? room.teamNames[side])}" autocomplete="off" /></label>`
      : `<strong>${teamName(side)}</strong>`;
    return `<section class="tower lobby-team team-${side}">
      <span class="presence ${online ? "online" : ""}">${label}</span>
      <div>${teamBadge(side)}${nameControl}
      ${isOwn && !ready[side]
        ? `<button type="button" class="primary-button" id="ready-up" ${connected && !readyAfterRename ? "" : "disabled"}>Я готов</button>`
        : `<span class="ready ${ready[side] ? "online" : ""}">${ready[side] ? icon("pick") + "Готов" : "Не готов"}</span>`}
      </div>
    </section>`;
  };
  const { teamSize, timerSeconds, sequence } = room.rules;
  app.innerHTML = `
    <div class="titlebar">
      <h1>Комната драфта</h1>
      ${ownSide === "A" ? `<button class="secondary-button" id="copy-opponent" type="button">${COPY_ICON}Ссылка сопернику</button>` : ""}
    </div>
    ${lastError ? `<div class="error-box">${escapeHtml(lastError)}</div>` : ""}
    <div class="teams">${SIDES.map(lobbyTeam).join("")}</div>
    <section class="panel padded plan">
      <div class="heading"><h2>${icon("order")}Порядок ходов</h2>
      <span>${teamSize}×${teamSize} · ${formatRoomBans(room.rules)} · ${timerSeconds} с на ход</span></div>
      ${turnStrip(sequence)}
    </section>
  `;
  const input = app.querySelector("[data-team-name]");
  input?.addEventListener("input", () => { nameDraft = input.value.slice(0, MAX_TEAM_NAME_LENGTH); });
  input?.addEventListener("change", () => saveTeamName(false));
  input?.addEventListener("keydown", event => {
    if (event.key === "Enter") input.blur();
  });
  if (input && editing) {
    input.focus({ preventScroll: true });
    input.setSelectionRange(cursor, cursor);
  }
  app.querySelector("#ready-up")?.addEventListener("click", () => saveTeamName(true));
  app.querySelector("#copy-opponent")?.addEventListener("click", () => void copyOpponentLink());
}

// Rename and ready are separate versioned writes. Wait for the accepted name before ready.
function saveTeamName(ready) {
  const side = captainSide();
  if (!connected || !side || room.ready?.[side]) return;
  const name = nameDraft?.trim() || room.teamNames[side];
  if (name !== room.teamNames[side]) {
    readyAfterRename = ready;
    if (ready) app.querySelector("#ready-up").disabled = true;
    if (!renameInFlight) {
      renameInFlight = true;
      sendRoomMessage({ type: "team-name", expectedVersion: room.version, name });
    }
  } else if (ready) {
    readyAfterRename = false;
    sendRoomMessage({ type: "ready", expectedVersion: room.version });
  } else {
    nameDraft = null;
  }
}

function formatRoomBans(rules) {
  const counts = rules.banCounts || rules.sequence.reduce((result, step) => {
    if (step.action === "ban") result[step.side] += 1;
    return result;
  }, { A: 0, B: 0 });
  if (counts.A === counts.B) return `${counts.A} бан${counts.A === 1 ? "" : counts.A < 5 ? "а" : "ов"} на команду`;
  return `Баны ${counts.A}/${counts.B}`;
}

function renderRoom() {
  if (!room) return renderLoadingRoom();
  if (room.status === "waiting") return renderLobby();
  if (room.status === "completed") {
    stopTimer();
    renderCompleted();
    return;
  }

  const step = currentStep(room);
  const canAct = canCurrentSeatAct(step);
  const roomHeroes = currentRoomHeroes();
  const selectedHero = selectedHeroId ? findRoomHero(selectedHeroId) : null;
  const role = runtimeMode === "solo" ? "Соло" : !connected ? "Нет связи"
    : !captainSide() ? "Зритель" : canAct ? "Ваш ход" : "Ход соперника";
  app.innerHTML = `
    ${lastError ? `<div class="error-box">${escapeHtml(lastError)}</div>` : ""}
    <div class="arena">
      ${renderTeamPanel("A")}
      <div class="panel turn team-${step.side}">
        <div>Ход ${room.currentStep + 1} / ${room.rules.sequence.length}<small>${role}</small></div>
        <div class="clock"><strong role="timer" id="draft-timer">${formatTimer(room)}</strong>
          <span>${teamName(step.side)} · ${step.action === "ban" ? "Бан" : "Пик"}</span></div>
        ${runtimeMode === "online" ? `<button class="secondary-button" id="copy-watch" type="button">${COPY_ICON}Пригласить зрителей</button>` : ""}
      </div>
      <section class="panel hero-panel team-${step.side}">
        <div class="heading"><h2>Герои <small id="found"></small></h2>
          <label class="search">${icon("search")}<input type="search" aria-label="Поиск героя" placeholder="Поиск героя" value="${escapeAttr(query)}" autocomplete="off"></label>
        </div>
        <div class="hero-grid">
          ${roomHeroes.map((hero) => renderHeroCard(hero, canAct)).join("")}
        </div>
        <p class="empty" hidden>Герои не найдены</p>
      </section>
      ${renderActionBar(selectedHero, step, canAct)}
      ${renderTeamPanel("B")}
    </div>
    <section class="panel timeline">${turnStrip(room.rules.sequence, room.currentStep)}</section>
  `;
  attachRoomEvents(canAct);
  attachImageFallbacks();
}

function renderTeamPanel(side) {
  const picks = room.picks[side];
  const bans = room.bans[side];
  const expectedBans = room.rules.sequence.filter(step => step.action === "ban" && step.side === side).length;
  const step = currentStep(room);
  const active = step?.side === side;
  const slots = (items, count, kind) => Array.from({ length: count }, (_, index) => {
    if (items[index]) return renderMiniHero(items[index], kind);
    const now = active && step.action === kind && index === items.length;
    return renderEmptySlot(kind, now);
  }).join("");
  return `
    <aside class="panel roster team-${side} ${active ? "active" : ""}">
      <div class="team-heading">${teamBadge(side)}<h2>${teamName(side)}</h2><small>${picks.length}/${room.rules.teamSize}</small></div>
      <div class="picks" style="--size:${room.rules.teamSize}">${slots(picks, room.rules.teamSize, "pick")}</div>
      ${expectedBans ? `<div class="bans"><small>Баны</small>${slots(bans, expectedBans, "ban")}</div>` : ""}
    </aside>
  `;
}

function renderMiniHero(heroId, kind) {
  const hero = findRoomHero(heroId);
  if (!hero) return "";
  return `<div class="slot ${kind}" title="${escapeAttr(hero.name)}"><img ${draftHeroImageAttributes(hero)} src="${escapeAttr(hero.image)}" alt="" /><span>${escapeHtml(hero.name)}</span></div>`;
}

function renderEmptySlot(kind, now) {
  const selectedHero = now && selectedHeroId ? findRoomHero(selectedHeroId) : null;
  const content = selectedHero ? selectedPortrait(selectedHero) : icon(kind === "ban" ? "ban" : "plus");
  return `<div class="slot ${kind} empty-slot ${now ? "now" : ""}">${content}</div>`;
}

function selectedPortrait(selectedHero) {
  return `<img ${draftHeroImageAttributes(selectedHero)} src="${escapeAttr(selectedHero.image)}" alt="${escapeAttr(selectedHero.name)}" />`;
}

function renderHeroCard(hero, canAct) {
  const used = heroUsageState(hero.id);
  const selected = hero.id === selectedHeroId;
  const stateLabel = used ? ` — ${teamName(used.side)}, ${used.action === "ban" ? "Бан" : "Пик"}` : "";
  return `<button class="hero-card ${used ? "used" : ""}" type="button" data-hero="${escapeAttr(hero.id)}"
      ${used || !canAct ? "disabled" : ""} aria-pressed="${selected}" aria-label="${escapeAttr(hero.name)}${stateLabel}">
      <img ${draftHeroImageAttributes(hero)} src="${escapeAttr(hero.image)}" alt="" decoding="async" />
      ${used ? `<span class="hero-state team-${used.side}">${icon(used.action)}${icon(used.side)}</span>` : ""}
      <span class="hero-name">${escapeHtml(hero.name)}</span>
    </button>`;
}

function heroUsageState(heroId) {
  for (const side of SIDES) {
    if (room.bans[side].includes(heroId)) return { side, action: "ban" };
    if (room.picks[side].includes(heroId)) return { side, action: "pick" };
  }
  return null;
}

function currentRoomHeroes() {
  return normalizeClientHeroRoster(room?.heroes) || heroCatalog;
}

function draftHeroImageAttributes(hero) {
  const staticHero = `/assets/heroes/${encodeURIComponent(hero.name.replaceAll(" ", "_"))}.png`;
  const apiHero = `/api/v1/content/game-assets/heroes/${encodeURIComponent(hero.name)}.png`;
  const remoteCandidates = Array.isArray(hero.imageCandidates) ? hero.imageCandidates.slice(0, 4) : [];
  const candidates = uniqueDraftHeroImages([
    hero.image,
    ...remoteCandidates,
    staticHero,
    ...(remoteCandidates.length ? [] : [apiHero]),
    "/assets/heroes/placeholder.svg",
  ]);
  return `data-draft-hero-candidates="${escapeAttr(JSON.stringify(candidates))}"`;
}

function findRoomHero(heroId) {
  return currentRoomHeroes().find((hero) => hero.id === heroId)
    || HERO_BY_ID.get(heroId)
    || null;
}

function stepHasCapacity(step) {
  if (!step || !room) return false;
  const items = room[step.action === "pick" ? "picks" : "bans"][step.side];
  const limit = step.action === "pick" ? room.rules.teamSize : room.rules.banCount;
  return items.length < limit;
}

function renderActionBar(selectedHero, step, canAct) {
  const action = step.action === "ban" ? "Забанить" : "Выбрать";
  const waiting = seat.role === "spectator" ? "Режим зрителя" : "Ход другой команды";
  return `<button type="button" class="primary-button confirm team-${step.side}" data-confirm-action
      ${!canAct || !selectedHero ? "disabled" : ""}>
      ${icon(step.action)}<span>${canAct ? `${action} ${selectedHero ? escapeHtml(selectedHero.name) : "героя"}` : waiting}</span>
    </button>`;
}

function renderCompleted() {
  const offsets = { pick: { A: 0, B: 0 }, ban: { A: 0, B: 0 } };
  const recap = room.rules.sequence.map(({ action, side }, index) => {
    const heroId = room[action === "pick" ? "picks" : "bans"][side][offsets[action][side]++];
    return `<li class="team-${side}">${renderMiniHero(heroId, action)}
      <span>${icon(action)} ${index + 1}</span></li>`;
  }).join("");
  app.innerHTML = `
    <div class="titlebar"><h1>Драфт завершён</h1>
      <button type="button" class="primary-button" data-restart-draft>${icon("reset")}Новый драфт</button></div>
    <div class="teams results">${SIDES.map(renderTeamPanel).join("")}</div>
    <section class="panel padded"><h2>${icon("order")}Все ходы</h2><ol class="recap">${recap}</ol></section>
  `;
  attachImageFallbacks();
  app.querySelector("[data-restart-draft]").addEventListener("click", () => {
    if (runtimeMode === "solo") sessionStorage.removeItem(SOLO_KEY);
    editorOpen = false;
    navigate("/draft");
  });
}

function attachRoomEvents(canAct) {
  const cards = app.querySelectorAll("[data-hero]");
  const search = app.querySelector(".search input");
  const confirm = app.querySelector("[data-confirm-action]");
  const filter = () => {
    const term = query.toLowerCase().trim();
    let count = 0;
    for (const card of cards) {
      card.hidden = !card.querySelector(".hero-name").textContent.toLowerCase().includes(term);
      if (!card.hidden) count++;
    }
    app.querySelector("#found").textContent = count;
    app.querySelector(".empty").hidden = count > 0;
  };
  search.addEventListener("input", () => {
    query = search.value;
    filter();
  });
  filter();
  for (const button of cards) {
    button.addEventListener("click", () => {
      if (!canAct || button.disabled) return;
      app.querySelector('.hero-card[aria-pressed="true"]')?.setAttribute("aria-pressed", "false");
      selectedHeroId = button.dataset.hero;
      button.setAttribute("aria-pressed", "true");
      const hero = findRoomHero(selectedHeroId);
      const slot = app.querySelector(".slot.now");
      slot.innerHTML = selectedPortrait(hero);
      attachImageFallbacks(slot);
      const step = currentStep(room);
      confirm.querySelector("span").textContent = `${step.action === "ban" ? "Забанить" : "Выбрать"} ${hero.name}`;
      confirm.disabled = false;
    });
  }
  confirm.addEventListener("click", () => void confirmAction());
  app.querySelector("#copy-watch")?.addEventListener("click", () => {
    void copyText(`${location.origin}/draft/${roomCode}`, "Ссылка зрителя скопирована");
  });
}

async function confirmAction() {
  if (!selectedHeroId || !room || !canCurrentSeatAct(currentStep(room))) return;
  query = "";
  if (runtimeMode === "solo") {
    room = applyLocalAction(room, selectedHeroId);
    selectedHeroId = null;
    sessionStorage.setItem(SOLO_KEY, JSON.stringify(room));
    deadlineSentVersion = null;
    renderRoom();
    startTimer();
    return;
  }
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    lastError = "Соединение ещё не восстановлено";
    renderRoom();
    return;
  }
  socket.send(JSON.stringify({ type: "action", expectedVersion: room.version, heroId: selectedHeroId }));
}

function sendRoomMessage(message) {
  if (socket?.readyState !== WebSocket.OPEN) {
    lastError = "Соединение ещё не восстановлено";
    if (room) renderRoom();
    return;
  }
  socket.send(JSON.stringify(message));
}

function canCurrentSeatAct(step) {
  if (!step || room.status !== "drafting" || !stepHasCapacity(step)) return false;
  return runtimeMode === "solo" || (connected && step.side === captainSide());
}

function connectRoom() {
  closeSocket();
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(`${protocol}//${location.host}/draft/ws/${encodeURIComponent(roomCode)}`);

  socket.addEventListener("open", (event) => {
    if (event.target !== socket) return;
    connected = true;
    reconnectAttempt = 0;
    lastError = "";
    socket.send(JSON.stringify({ type: "hello", role: seat.role, token: seat.token }));
    if (room) renderRoom();
  });

  socket.addEventListener("message", (event) => {
    if (event.target !== socket) return;
    let message;
    try {
      message = JSON.parse(event.data);
    } catch {
      return;
    }
    if (message.type === "state" && message.room) {
      if (!room || message.room.version >= room.version) {
        if (room?.currentStep !== message.room.currentStep) {
          selectedHeroId = null;
          query = "";
        }
        room = message.room;
        const side = captainSide();
        if (side && room.status === "waiting" && renameInFlight) {
          renameInFlight = false;
          const accepted = nameDraft?.trim() === room.teamNames[side];
          if (accepted) nameDraft = null;
          if (accepted && readyAfterRename) saveTeamName(true);
          readyAfterRename = false;
        }
        deadlineSentVersion = null;
        lastError = "";
        renderRoom();
        startTimer();
      }
      return;
    }
    if (message.type === "error") {
      readyAfterRename = false;
      renameInFlight = false;
      lastError = message.error || "Действие отклонено";
      if (message.room && (!room || message.room.version >= room.version)) room = message.room;
      renderRoom();
    }
  });

  socket.addEventListener("close", (event) => {
    if (event.target !== socket) return;
    connected = false;
    readyAfterRename = false;
    renameInFlight = false;
    if (event.code === 4404) {
      lastError = "Драфт больше не существует";
      renderExpiredRoom();
      return;
    }
    if (event.code === 4001) {
      lastError = "Место капитана открыто в другой вкладке. Эта вкладка больше не переподключается как капитан.";
      if (room) renderRoom();
      return;
    }
    if (event.code === 4403) {
      sessionStorage.removeItem(`${SEAT_KEY_PREFIX}${roomCode}`);
      seat = { role: "spectator", token: null };
      lastError = "Ссылка капитана недействительна. Открыт режим зрителя.";
    }
    if (room) renderRoom();
    scheduleReconnect();
  });

  socket.addEventListener("error", (event) => {
    if (event.target === socket) connected = false;
  });
}

function scheduleReconnect() {
  if (runtimeMode !== "online" || reconnectHandle) return;
  const delay = Math.min(10000, 500 * 2 ** reconnectAttempt) + Math.floor(Math.random() * 350);
  reconnectAttempt = Math.min(reconnectAttempt + 1, 6);
  reconnectHandle = window.setTimeout(() => {
    reconnectHandle = null;
    connectRoom();
  }, delay);
}

function closeSocket() {
  if (reconnectHandle) {
    clearTimeout(reconnectHandle);
    reconnectHandle = null;
  }
  if (socket) {
    socket.close(1000, "navigation");
    socket = null;
  }
  connected = false;
}

function recoverSeat(code) {
  const hash = new URLSearchParams(location.hash.replace(/^#/u, ""));
  const joinToken = hash.get("join");
  if (joinToken && joinToken.length <= 256) {
    const recovered = { role: "guest", token: joinToken };
    sessionStorage.setItem(`${SEAT_KEY_PREFIX}${code}`, JSON.stringify(recovered));
    history.replaceState({}, "", `/draft/${encodeURIComponent(code)}`);
    return recovered;
  }
  const stored = readJson(sessionStorage.getItem(`${SEAT_KEY_PREFIX}${code}`));
  if (stored && ["host", "guest"].includes(stored.role) && typeof stored.token === "string") return stored;
  return { role: "spectator", token: null };
}

async function copyOpponentLink() {
  const token = sessionStorage.getItem(`${INVITE_KEY_PREFIX}${roomCode}`);
  if (!token) {
    lastError = "Секрет приглашения недоступен в этой вкладке. Создайте новую комнату, если нужна новая ссылка.";
    renderRoom();
    return;
  }
  await copyText(`${location.origin}/draft/${roomCode}#join=${encodeURIComponent(token)}`, "Ссылка сопернику скопирована");
}

async function copyText(value, successMessage) {
  try {
    await navigator.clipboard.writeText(value);
    lastError = "";
    showTransientNotice(successMessage);
  } catch {
    window.prompt("Скопируйте ссылку:", value);
  }
}

function showTransientNotice(message) {
  const node = document.createElement("div");
  node.className = "notice";
  node.style.position = "fixed";
  node.style.right = "14px";
  node.style.bottom = "14px";
  node.style.zIndex = "60";
  node.textContent = message;
  document.body.appendChild(node);
  setTimeout(() => node.remove(), 1800);
}

function startTimer() {
  stopTimer();
  if (!room || room.status !== "drafting" || !room.turnDeadlineAt) return;
  updateTimer();
  timerHandle = window.setInterval(updateTimer, 250);
}

function stopTimer() {
  if (timerHandle) {
    clearInterval(timerHandle);
    timerHandle = null;
  }
}

function updateTimer() {
  if (!room || !room.turnDeadlineAt || room.status !== "drafting") {
    stopTimer();
    return;
  }
  const remaining = Math.max(0, room.turnDeadlineAt - Date.now());
  const timer = document.querySelector("#draft-timer");
  if (timer) {
    timer.textContent = formatMilliseconds(remaining);
    timer.classList.toggle("low", remaining <= 8000);
  }
  if (remaining > 0 || deadlineSentVersion === room.version) return;
  deadlineSentVersion = room.version;
  if (runtimeMode === "solo") {
    room = applyLocalTimeout(room, currentRoomHeroes().map((hero) => hero.id));
    selectedHeroId = null;
    query = "";
    sessionStorage.setItem(SOLO_KEY, JSON.stringify(room));
    renderRoom();
    startTimer();
    return;
  }
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type: "deadline", expectedVersion: room.version }));
  }
}

function formatTimer(value) {
  if (value.status === "waiting") return "—";
  if (!value.turnDeadlineAt) return "—";
  return formatMilliseconds(Math.max(0, value.turnDeadlineAt - Date.now()));
}

function formatMilliseconds(ms) {
  const totalSeconds = Math.ceil(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = String(totalSeconds % 60).padStart(2, "0");
  return `${minutes}:${seconds}`;
}

function renderExpiredRoom() {
  stopTimer();
  app.innerHTML = `<section class="panel message-panel">
    <h1>Драфт больше не существует</h1>
    <p>Комнаты временные и удаляются после завершения или простоя.</p>
    <a class="primary-button" href="/draft">Создать новый</a>
  </section>`;
}

function renderNotFound() {
  app.innerHTML = `<section class="panel message-panel">
    <h1>Страница не найдена</h1><a class="primary-button" href="/draft">К драфтам</a>
  </section>`;
}

function attachImageFallbacks(root = app) {
  root.querySelectorAll("img[data-draft-hero-candidates]").forEach((image) => {
    image.addEventListener("error", () => {
      let candidates = [];
      try {
        candidates = JSON.parse(image.dataset.draftHeroCandidates || "[]");
      } catch {
        candidates = [];
      }
      const source = image.getAttribute("src") || "";
      const sourceIndex = candidates.indexOf(source);
      const nextIndex = sourceIndex + 1;
      if (sourceIndex >= 0 && nextIndex < candidates.length) {
        image.setAttribute("src", candidates[nextIndex]);
        return;
      }
      image.style.visibility = "hidden";
    });
  });
}

function navigate(path) {
  history.pushState({}, "", path);
  route();
}

function normalizePath(value) {
  const path = value.replace(/\/{2,}/gu, "/");
  return path.length > 1 && path.endsWith("/") ? path.slice(0, -1) : path;
}

function readJson(value) {
  try {
    return value ? JSON.parse(value) : null;
  } catch {
    return null;
  }
}

async function safeJson(response) {
  try {
    return await response.json();
  } catch {
    return null;
  }
}

function errorMessage(value) {
  return value instanceof Error ? value.message : "Неизвестная ошибка";
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function escapeAttr(value) {
  return escapeHtml(value).replaceAll("`", "&#096;");
}
