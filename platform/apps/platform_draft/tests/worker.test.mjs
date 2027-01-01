import assert from "node:assert/strict";
import { readdir } from "node:fs/promises";
import test from "node:test";

import { requireCandidateHeroes } from "../candidate-heroes.mjs";
import worker, { DraftRoom } from "../worker.js";
import { advanceLobbyIntent, buildRules, createDefaultSequence } from "../public/draft-core.js";
import { HERO_CDN_BASE } from "../public/heroes.js";

function makeEnvironment() {
  const created = [];
  const stub = {
    fetch(input, init) {
      const request = new Request(input, init);
      return request.json().then((body) => {
        created.push(body);
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" }
        });
      });
    }
  };
  return {
    created,
    env: {
      ALLOWED_ORIGIN: "https://old-sparky.com",
      DRAFT_ROOMS: {
        idFromName: (name) => name,
        get: () => stub
      }
    }
  };
}

async function createRoom(body, environment = makeEnvironment(), origin = "https://old-sparky.com") {
  const response = await worker.fetch(
    new Request("https://old-sparky.com/draft/api/rooms", {
      method: "POST",
      headers: {
        Origin: origin,
        "content-type": "application/json"
      },
      body: JSON.stringify(body)
    }),
    environment.env
  );
  return { response, environment };
}

test("legacy result path is not served as a Draft room shell", async () => {
  let requestedPath = null;
  const response = await worker.fetch(new Request("https://old-sparky.com/draft/result"), {
    ASSETS: {
      fetch(request) {
        requestedPath = new URL(request.url).pathname;
        return new Response("Not found", { status: 404 });
      }
    }
  });

  assert.equal(response.status, 404);
  assert.equal(requestedPath, "/draft/result");
});

test("Draft documents restrict scripts, images, frames and room sockets to their owners", async () => {
  for (const [origin, socketOrigin] of [
    ["https://old-sparky.com", "wss://old-sparky.com"],
    ["http://127.0.0.1:8787", "ws://127.0.0.1:8787"],
  ]) {
    const response = await worker.fetch(new Request(`${origin}/draft`), {
      ASSETS: { fetch: () => new Response("<main id=\"app\"></main>") },
    });
    const directives = response.headers.get("Content-Security-Policy")?.split("; ");
    assert.deepEqual(directives, [
      "default-src 'self'",
      "base-uri 'none'",
      "object-src 'none'",
      "frame-ancestors 'self'",
      "form-action 'self'",
      "script-src 'self'",
      "style-src 'self'",
      "style-src-attr 'unsafe-inline'",
      "img-src 'self' https://cdn.old-sparky.com",
      `connect-src 'self' ${socketOrigin}`,
      "frame-src 'none'",
    ]);
  }
});

test("does not expose Static Assets cache status as the outer response status", async () => {
  const response = await worker.fetch(new Request("https://old-sparky.com/draft/app.js"), {
    ASSETS: {
      fetch() {
        return Promise.resolve(new Response("canary-A", {
          headers: {
            "content-type": "text/javascript",
            "CF-Cache-Status": "HIT",
            Age: "42"
          }
        }));
      }
    }
  });

  assert.equal(response.status, 200);
  assert.equal(await response.text(), "canary-A");
  assert.equal(response.headers.get("CF-Cache-Status"), null);
  assert.equal(response.headers.get("Age"), null);
  assert.equal(response.headers.get("X-Old-Sparky-Draft-Asset-Cache-Status"), "HIT");
  assert.equal(response.headers.get("Cache-Control"), "no-store, max-age=0");
});

test("normalizes a Static Assets conditional response", async () => {
  const response = await worker.fetch(new Request("https://old-sparky.com/draft/app.js"), {
    ASSETS: {
      fetch() {
        return Promise.resolve(new Response(null, {
          status: 304,
          headers: {
            "content-type": "text/javascript",
            "CF-Cache-Status": "HIT",
            ETag: '"asset-A"'
          }
        }));
      }
    }
  });

  assert.equal(response.status, 304);
  assert.equal(response.headers.get("CF-Cache-Status"), null);
  assert.equal(response.headers.get("X-Old-Sparky-Draft-Asset-Cache-Status"), "HIT");
  assert.equal(response.headers.get("Cache-Control"), "no-store, max-age=0");
  assert.equal(response.headers.get("ETag"), '"asset-A"');
});

test("same-origin room creation works without an Origin header", async () => {
  const environment = makeEnvironment();
  const response = await worker.fetch(
    new Request("https://old-sparky.com/draft/api/rooms", {
      method: "POST",
      headers: { "content-type": "application/json" },
    body: JSON.stringify({ presetId: "6v6-no-bans", timerSeconds: 30 })
    }),
    environment.env
  );
  assert.equal(response.status, 201);
  assert.equal(environment.created.length, 1);
});

test("offline roster preserves room IDs and binds every portrait to its generated WebP", async () => {
  const response = await worker.fetch(new Request("https://old-sparky.com/draft/api/heroes"), makeEnvironment().env);
  const { heroes } = await response.json();
  const files = await readdir(new URL("../../platform_web/public/assets/heroes/", import.meta.url));
  const portraits = files.filter((file) => file.endsWith(".png")).sort();
  assert.equal(heroes.length, 44);
  assert.deepEqual(heroes.map(({ name }) => name.replaceAll(" ", "_") + ".png").sort(), portraits);
  const roomIds = new Map([
    ["Deadman Danny", "deadpack"],
    ["Nurse Harrow", "nurse"],
    ["Rat King", "ratking"],
    ["Solomon", "chessmaster"],
    ["Violet", "artist"]
  ]);
  for (const { id, name, image } of heroes) {
    const slug = name.toLowerCase().replaceAll("&", "and").replaceAll(" ", "-");
    assert.equal(id, roomIds.get(name) ?? slug);
    assert.equal(image, `${HERO_CDN_BASE}/${slug}.webp`);
  }
});

test("candidate acceptance binds the complete fallback roster to its unique versioned portraits", async () => {
  const response = await worker.fetch(new Request("https://old-sparky.com/draft/api/heroes"), makeEnvironment().env);
  const { heroes } = await response.json();
  const base = `https://cdn.old-sparky.com/draft/heroes/${"a".repeat(64)}`;
  const roster = heroes.map((hero) => ({ ...hero, image: hero.image.replace(HERO_CDN_BASE, base) }));
  const entries = heroes.map(({ name }) => ({
    name: name.toLowerCase().replaceAll("&", "and").replaceAll(" ", "-") + ".webp"
  }));
  requireCandidateHeroes(roster, entries, base);

  const baba = roster.findIndex(({ id }) => id === "baba");
  const violet = roster.findIndex(({ id }) => id === "artist");
  const invalid = (candidate, manifest = entries) =>
    assert.throws(() => requireCandidateHeroes(candidate, manifest, base), /Draft candidate/u);

  invalid(roster.slice(1));
  invalid([...roster, roster[0]]);
  invalid(roster.toReversed());
  invalid(roster.with(baba, roster[violet]));
  invalid(roster.with(baba, { ...roster[baba], name: "Other" }));
  invalid(roster.with(violet, { ...roster[violet], id: "violet" }));
  invalid(roster.with(baba, { ...roster[baba], image: "/api/v1/content/game-assets/heroes/Baba.png" }));
  invalid(roster.with(violet, { ...roster[violet], image: `${base}/artist.webp` }));
  invalid(roster.with(baba, { ...roster[baba], image: `${base}/baba.webp?variant=1` }));
  invalid(roster.with(baba, { ...roster[baba], image: `${HERO_CDN_BASE}/baba.webp` }));
  const swapped = structuredClone(roster);
  [swapped[baba].image, swapped[violet].image] = [swapped[violet].image, swapped[baba].image];
  invalid(swapped);
  invalid(roster, entries.slice(1));
  invalid(roster, [...entries, { name: "extra.webp" }]);
  invalid(roster, entries.with(baba, entries[violet]));
  invalid(roster, entries.with(violet, { name: "artist.webp" }));
});

test("game-assets roster is cached, falls back to the last source, and is pinned to new rooms", async () => {
  const originalFetch = globalThis.fetch;
  const originalNow = Date.now;
  const startedAt = originalNow();
  let fetchCount = 0;
  let lastFetchOptions = null;
  globalThis.fetch = async (input, options) => {
    fetchCount += 1;
    lastFetchOptions = options;
    assert.equal(new URL(input).href, "https://old-sparky.com/api/v1/content/game-assets");
    return new Response(JSON.stringify({
      heroes: [
        {
          draft_id: "baba",
          name: "Baba",
          image_url: "/api/v1/content/game-assets/heroes/Baba.png"
        },
        {
          draft_id: "hero_future",
          name: "Future Hero",
          image_url: "https://cdn.old-sparky.com/draft/heroes/v1/future-hero.webp",
          image_candidates: [
            "https://cdn.old-sparky.com/draft/heroes/v1/future-hero.webp",
            "https://cdn.old-sparky.com/draft/heroes/v1/future-hero-alt.webp",
            "https://cdn.old-sparky.com/draft/heroes/v1/future-hero-alt.webp",
            "https://untrusted.example/future-hero.webp"
          ]
        },
        {
          draft_id: "hero_future",
          name: "Future Hero Alias",
          image_url: "/api/v1/content/game-assets/heroes/Future%20Hero.png"
        },
        {
          draft_id: "blank_name",
          name: "   "
        },
        {
          draft_id: "long_name",
          name: "x".repeat(121)
        }
      ]
    }), { headers: { "content-type": "application/json" } });
  };
  try {
    const environment = makeEnvironment();
    environment.env.GAME_ASSETS_URL = "https://old-sparky.com/api/v1/content/game-assets";
    const rosterResponse = await worker.fetch(
      new Request("https://old-sparky.com/draft/api/heroes"),
      environment.env
    );
    const roster = await rosterResponse.json();
    assert.equal(rosterResponse.status, 200);
    assert.deepEqual(roster.heroes.map(({ id, name }) => ({ id, name })), [
      { id: "baba", name: "Baba" },
      { id: "hero_future", name: "Future Hero" }
    ]);
    assert.equal(roster.heroes[0].image, `${HERO_CDN_BASE}/baba.webp`);
    assert.deepEqual(roster.heroes[0].imageCandidates, [
      `${HERO_CDN_BASE}/baba.webp`,
      "/api/v1/content/game-assets/heroes/Baba.png"
    ]);
    assert.deepEqual(roster.heroes[1], {
      id: "hero_future",
      name: "Future Hero",
      image: "https://cdn.old-sparky.com/draft/heroes/v1/future-hero.webp",
      imageCandidates: [
        "https://cdn.old-sparky.com/draft/heroes/v1/future-hero.webp",
        "https://cdn.old-sparky.com/draft/heroes/v1/future-hero-alt.webp"
      ]
    });
    assert.equal(fetchCount, 1);
    assert.equal(lastFetchOptions.redirect, "manual");

    const created = await createRoom(
      { presetId: "standard", timerSeconds: 30 },
      environment
    );
    assert.equal(created.response.status, 201);
    assert.deepEqual(environment.created[0].heroRoster, roster.heroes);
    assert.equal(fetchCount, 1);

    Date.now = () => startedAt + 5 * 60 * 1000 + 1;
    globalThis.fetch = async () => {
      throw new Error("game-assets API unavailable");
    };
    const staleResponse = await worker.fetch(
      new Request("https://old-sparky.com/draft/api/heroes"),
      environment.env
    );
    const staleRoster = await staleResponse.json();
    assert.deepEqual(staleRoster.heroes, roster.heroes);

    const nextRoom = await createRoom(
      { presetId: "standard", timerSeconds: 30 },
      environment
    );
    assert.equal(nextRoom.response.status, 201);
    assert.deepEqual(environment.created[1].heroRoster, roster.heroes);

    Date.now = () => startedAt + 10 * 60 * 1000 + 2;
    fetchCount = 0;
    globalThis.fetch = async (input, options) => {
      fetchCount += 1;
      lastFetchOptions = options;
      assert.equal(new URL(input).href, "https://old-sparky.com/api/v1/content/game-assets");
      return new Response(null, {
        status: 302,
        headers: { location: "https://untrusted.example/catalog" }
      });
    };
    const redirectResponse = await worker.fetch(
      new Request("https://old-sparky.com/draft/api/heroes"),
      environment.env
    );
    const redirectRoster = await redirectResponse.json();
    assert.deepEqual(redirectRoster.heroes, roster.heroes);
    assert.equal(fetchCount, 1);
    assert.equal(lastFetchOptions.redirect, "manual");
  } finally {
    globalThis.fetch = originalFetch;
    Date.now = originalNow;
  }
});

test("room snapshot validates actions and timeout picks against its pinned roster", async () => {
  const environment = makeDraftRoomContext();
  const draft = new DraftRoom(environment.ctx, {});
  const heroes = [
    { id: "baba", name: "Baba", image: "/api/v1/content/game-assets/heroes/Baba.png" },
    { id: "hero_future", name: "Future Hero", image: "/api/v1/content/game-assets/heroes/Future%20Hero.png" }
  ];
  const normalizedHeroes = heroes.map((hero) => ({ ...hero, imageCandidates: [hero.image] }));
  await draft.create(new Request("https://draft-room.internal/create", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      rules: buildRules("standard", 30, {
        teamSize: 2,
        banCount: 0,
        sequence: [
          { action: "pick", side: "A" },
          { action: "pick", side: "B" },
          { action: "pick", side: "B" },
          { action: "pick", side: "A" }
        ]
      }),
      teamNames: { A: "Команда A", B: "Команда B" },
      hostToken: "host-token-12345678901234567890",
      guestToken: "guest-token-12345678901234567890",
      heroRoster: heroes
    })
  }));

  let room = await environment.storage.get("room");
  room.status = "drafting";
  room.turnDeadlineAt = Date.now() + 30_000;
  await environment.storage.put("room", room);
  const host = new FakeSocket({ role: "host", authenticated: true, count: 0, windowStartedAt: Date.now() });
  environment.sockets.push(host);

  await draft.webSocketMessage(host, JSON.stringify({ type: "action", expectedVersion: room.version, heroId: "abrams" }));
  assert.equal(host.messages.at(-1).error, "Неизвестный герой");
  assert.deepEqual(host.messages.at(-1).room.heroes, normalizedHeroes);

  await draft.webSocketMessage(host, JSON.stringify({ type: "action", expectedVersion: room.version, heroId: "baba" }));
  room = await environment.storage.get("room");
  assert.deepEqual(room.picks.A, ["baba"]);
  assert.deepEqual(host.messages.at(-1).room.heroes, normalizedHeroes);

  room.turnDeadlineAt = Date.now() - 1;
  await environment.storage.put("room", room);
  await draft.webSocketMessage(host, JSON.stringify({ type: "deadline", expectedVersion: room.version }));
  room = await environment.storage.get("room");
  assert.deepEqual(room.picks.B, ["hero_future"]);
  assert.deepEqual(host.messages.at(-1).room.heroes, normalizedHeroes);
});

test("room creation rejects an indefinite timer", async () => {
  const { response, environment } = await createRoom({ presetId: "standard", timerSeconds: 0 });
  assert.equal(response.status, 400);
  assert.equal(environment.created.length, 0);
});

test("local browser origins with a port are accepted for development", async () => {
  const { response } = await createRoom({ presetId: "6v6-no-bans", timerSeconds: 30 }, makeEnvironment(), "http://localhost:8788");
  assert.equal(response.status, 201);
});

test("Wrangler local websocket origins are accepted during local development", async () => {
  const environment = makeEnvironment();
  const response = await worker.fetch(
    new Request("http://old-sparky.com/draft/api/rooms", {
      method: "POST",
      headers: {
        Origin: "http://old-sparky.com",
        "content-type": "application/json"
      },
        body: JSON.stringify({ presetId: "6v6-no-bans", timerSeconds: 30 })
    }),
    environment.env
  );
  assert.equal(response.status, 201);
});

test("same-origin browser requests may use their same-origin referrer", async () => {
  const environment = makeEnvironment();
  const response = await worker.fetch(
    new Request("https://old-sparky.com/draft/api/rooms", {
      method: "POST",
      headers: {
        Referer: "https://old-sparky.com/draft",
        "content-type": "application/json"
      },
      body: JSON.stringify({ presetId: "6v6-no-bans", timerSeconds: 30 })
    }),
    environment.env
  );
  assert.equal(response.status, 201);
});

class MemoryStorage {
  constructor() {
    this.values = new Map();
    this.alarmAt = null;
  }

  async get(key) { return structuredClone(this.values.get(key)); }
  async put(key, value) { this.values.set(key, structuredClone(value)); }
  async setAlarm(value) { this.alarmAt = value; }
  async deleteAll() { this.values.clear(); }
}

class FakeSocket {
  constructor(attachment) {
    this.attachment = attachment;
    this.messages = [];
    this.closes = [];
    this.bufferedAmount = 0;
  }

  serializeAttachment(value) { this.attachment = value; }
  deserializeAttachment() { return this.attachment; }
  send(value) { this.messages.push(JSON.parse(value)); }
  close(code, reason) { this.closes.push({ code, reason }); }
}

function makeDraftRoomContext() {
  const sockets = [];
  const storage = new MemoryStorage();
  return {
    storage,
    sockets,
    ctx: {
      storage,
      acceptWebSocket() {},
      getWebSockets: () => sockets
    }
  };
}

const HOST_TOKEN = "host-token-12345678901234567890";
const GUEST_TOKEN = "guest-token-12345678901234567890";
const FIXED_NOW = 1_800_000_000_000;

async function seedDraftRoom(rules = buildRules("standard", 30)) {
  const environment = makeDraftRoomContext();
  const draft = new DraftRoom(environment.ctx, {});
  await draft.create(new Request("https://draft-room.internal/create", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      rules,
      teamNames: { A: "Команда A", B: "Команда B" },
      hostToken: HOST_TOKEN,
      guestToken: GUEST_TOKEN
    })
  }));
  return { ...environment, draft };
}

function openSocket(sockets, role = "pending") {
  const ws = new FakeSocket({ role, authenticated: role !== "pending", count: 0, windowStartedAt: Date.now() });
  sockets.push(ws);
  return ws;
}

function sendCommand(draft, ws, command) {
  return draft.webSocketMessage(ws, JSON.stringify(command));
}

async function startDraft(rules) {
  const environment = await seedDraftRoom(rules);
  const { draft, sockets } = environment;
  const host = openSocket(sockets, "host");
  const guest = openSocket(sockets, "guest");
  await sendCommand(draft, host, { type: "ready", expectedVersion: 1 });
  await sendCommand(draft, guest, { type: "ready", expectedVersion: 2 });
  return { ...environment, host, guest };
}

test("online room creation preserves the submitted custom sequence", async () => {
  const { response, environment } = await createRoom({
    presetId: "standard",
    timerSeconds: 30,
    firstMove: "B",
    customRules: {
      teamSize: 2,
      banCount: 2,
      sequence: [
        { action: "ban", side: "B" },
        { action: "pick", side: "A" },
        { action: "ban", side: "A" },
        { action: "pick", side: "B" },
        { action: "pick", side: "A" },
        { action: "pick", side: "B" }
      ]
    },
    teamNames: { A: "Alpha", B: "Bravo" }
  });

  assert.equal(response.status, 201);
  assert.equal(environment.created.length, 1);
  assert.deepEqual(environment.created[0].rules, {
    presetId: "standard",
    teamSize: 2,
    banCount: 2,
    banCounts: { A: 1, B: 1 },
    firstSide: "B",
    timerSeconds: 30,
    sequence: [
      { action: "ban", side: "B", index: 0 },
      { action: "pick", side: "A", index: 1 },
      { action: "ban", side: "A", index: 2 },
      { action: "pick", side: "B", index: 3 },
      { action: "pick", side: "A", index: 4 },
      { action: "pick", side: "B", index: 5 }
    ]
  });
});

test("room team names are capped at fifteen characters", async () => {
  const longName = "12345678901234567890";
  const { response, environment } = await createRoom({
    presetId: "standard",
    timerSeconds: 30,
    teamNames: { A: longName, B: longName }
  });

  assert.equal(response.status, 201);
  assert.equal(environment.created[0].teamNames.A, longName.slice(0, 15));
  assert.equal(environment.created[0].teamNames.B, longName.slice(0, 15));
});

test("online room creation rejects custom settings the browser would otherwise normalize", async () => {
  const { response, environment } = await createRoom({
    presetId: "standard",
    timerSeconds: 30,
    customRules: {
      teamSize: 2,
      banCount: 1,
      sequence: [
        { action: "ban", side: "A" },
        { action: "pick", side: "A" },
        { action: "pick", side: "B" },
        { action: "pick", side: "A" },
        { action: "pick", side: "B" }
      ],
      extra: true
    }
  });

  assert.equal(response.status, 400);
  assert.equal(environment.created.length, 0);
});

test("online room creation rejects unbalanced custom picks and extra settings", async () => {
  const { response, environment } = await createRoom({
    presetId: "standard",
    timerSeconds: 30,
    customRules: {
      teamSize: 4,
      banCount: 0,
      sequence: [
        { action: "pick", side: "A" },
        { action: "pick", side: "A" },
        { action: "pick", side: "A" },
        { action: "pick", side: "A" },
        { action: "pick", side: "B" },
        { action: "pick", side: "B" },
        { action: "pick", side: "B" },
        { action: "pick", side: "A" }
      ]
    }
  });

  assert.equal(response.status, 400);
  assert.equal(environment.created.length, 0);
});

test("online room creation rejects a sequence above the selected per-team ban limit", async () => {
  const { response, environment } = await createRoom({
    presetId: "standard",
    timerSeconds: 30,
    customRules: {
      teamSize: 2,
      banCount: 1,
      sequence: [
        { action: "ban", side: "A" },
        { action: "ban", side: "A" },
        { action: "pick", side: "A" },
        { action: "pick", side: "B" },
        { action: "pick", side: "A" },
        { action: "pick", side: "B" }
      ]
    }
  });

  assert.equal(response.status, 400);
  assert.equal(environment.created.length, 0);
});

test("online room stays in lobby until both seats are ready and syncs team names", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const host = new FakeSocket({ role: "host", authenticated: true, count: 0, windowStartedAt: Date.now() });
  const guest = new FakeSocket({ role: "guest", authenticated: true, count: 0, windowStartedAt: Date.now() });
  sockets.push(host, guest);

  const name = "123456789012345";
  await draft.webSocketMessage(host, JSON.stringify({ type: "team-name", expectedVersion: 1, name }));
  let room = await storage.get("room");
  assert.equal(room.status, "waiting");
  assert.equal(room.teamNames.A, name);
  assert.equal(room.version, 2);
  assert.equal(guest.messages.at(-1).room.teamNames.A, name);
  assert.equal(guest.messages.at(-1).room.version, 2);

  await draft.webSocketMessage(host, JSON.stringify({ type: "team-name", expectedVersion: 2, name: "1234567890123456" }));
  room = await storage.get("room");
  assert.equal(room.teamNames.A, name);
  assert.equal(room.version, 2);
  assert.equal(host.messages.at(-1).error, "Название команды слишком длинное");

  await draft.webSocketMessage(host, JSON.stringify({ type: "ready", expectedVersion: 2 }));
  room = await storage.get("room");
  assert.equal(room.status, "waiting");
  assert.deepEqual(room.ready, { A: true, B: false });

  await draft.webSocketMessage(host, JSON.stringify({ type: "team-name", expectedVersion: 3, name: "Locked" }));
  room = await storage.get("room");
  assert.equal(room.teamNames.A, name);
  assert.equal(host.messages.at(-1).type, "error");

  await draft.webSocketMessage(guest, JSON.stringify({ type: "ready", expectedVersion: 3 }));
  room = await storage.get("room");
  assert.equal(room.status, "drafting");
  assert.deepEqual(room.ready, { A: true, B: true });
  assert.equal(room.currentStep, 0);
  assert.ok(host.messages.some((message) => message.type === "state" && message.room.status === "drafting"));
});

test("stale lobby commands resync the room without an error notice", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const host = new FakeSocket({ role: "host", authenticated: true, count: 0, windowStartedAt: Date.now() });
  sockets.push(host);

  await draft.webSocketMessage(host, JSON.stringify({ type: "ready", expectedVersion: 0 }));
  const room = await storage.get("room");
  assert.equal(room.version, 1);
  assert.equal(host.messages.at(-1).type, "state");
  assert.equal(host.messages.at(-1).error, undefined);
});

test("simultaneous captain renames and Ready survive a spectator arrival and stale replies", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  function captain(role, side, name) {
    const ws = new FakeSocket({ role, authenticated: true, count: 0, windowStartedAt: Date.now() });
    sockets.push(ws);
    let intent = { name, ready: false };
    const reconcile = () => {
      const { pending, message, conflict } = advanceLobbyIntent(intent, ws.messages.at(-1).room, side);
      assert.equal(conflict, undefined);
      intent = pending;
      return message;
    };
    return {
      ws, reconcile,
      ready() {
        intent.ready = true;
        assert.equal(reconcile(), undefined);
      }
    };
  }
  const host = captain("host", "A", "Frost");
  const guest = captain("guest", "B", "Rain");
  draft.broadcastState(await storage.get("room"));
  const hostRename = host.reconcile();
  const guestRename = guest.reconcile();
  host.ready();
  guest.ready();

  const spectator = new FakeSocket({ role: "pending" });
  sockets.push(spectator);
  await draft.authenticateSocket(spectator, { role: "spectator" }, spectator.deserializeAttachment());
  assert.equal(host.reconcile(), undefined);
  assert.equal(guest.reconcile(), undefined);

  const send = (client, command) => draft.webSocketMessage(client.ws, JSON.stringify(command));
  await send(host, hostRename);
  const hostReady = host.reconcile();
  const guestRetry = guest.reconcile();
  assert.deepEqual(hostReady, { type: "ready", expectedVersion: 2 });
  assert.deepEqual(guestRetry, { type: "team-name", name: "Rain", expectedVersion: 2 });
  await send(guest, guestRename);
  assert.equal(guest.reconcile(), undefined);
  await send(guest, guestRetry);
  const guestReady = guest.reconcile();
  await send(host, hostReady);
  await send(host, host.reconcile());
  await send(guest, guestReady);
  await send(guest, guest.reconcile());

  const room = await storage.get("room");
  assert.equal(room.status, "drafting");
  assert.deepEqual(room.teamNames, { A: "Frost", B: "Rain" });
  assert.deepEqual(room.ready, { A: true, B: true });
  assert.equal(host.reconcile(), undefined);
  assert.equal(guest.reconcile(), undefined);
});

test("persistent version conflicts stop lobby writes and never ready the wrong name", () => {
  const room = { status: "waiting", teamNames: { A: "Old" } };
  let intent = { name: "New", ready: true };
  for (let version = 1; version <= 6; version++) {
    const { message, pending } = advanceLobbyIntent(intent, { ...room, version }, "A");
    assert.equal(message.type, "team-name");
    intent = pending;
  }
  assert.deepEqual(advanceLobbyIntent(intent, { ...room, version: 7 }, "A"), { pending: null, conflict: true });
});

for (const [disconnectedRole, otherRole, token] of [
  ["host", "guest", HOST_TOKEN],
  ["guest", "host", GUEST_TOKEN]
]) {
  test(`ready lobby starts after the ${disconnectedRole} reconnects`, async () => {
    const { draft, storage, sockets } = await seedDraftRoom();
    const captain = openSocket(sockets, disconnectedRole);
    await sendCommand(draft, captain, { type: "ready", expectedVersion: 1 });
    sockets.pop();
    const other = openSocket(sockets, otherRole);
    await sendCommand(draft, other, { type: "ready", expectedVersion: 2 });
    let room = await storage.get("room");
    assert.equal(room.status, "waiting");
    assert.deepEqual(room.ready, { A: true, B: true });

    const reconnected = openSocket(sockets);
    await sendCommand(draft, reconnected, { type: "hello", role: disconnectedRole, token });
    room = await storage.get("room");
    assert.equal(room.status, "drafting");
    assert.ok(room.turnStartedAt);
  });
}

test("pending commands and invalid captain claims preserve the live seats and room", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const host = openSocket(sockets);
  const guest = openSocket(sockets);
  await sendCommand(draft, host, { type: "hello", role: "host", token: HOST_TOKEN });
  await sendCommand(draft, guest, { type: "hello", role: "guest", token: GUEST_TOKEN });
  const initial = await storage.get("room");
  assert.deepEqual(host.messages.at(-1)?.room.presence, { A: true, B: true });

  const pending = openSocket(sockets);
  await sendCommand(draft, pending, { type: "ready", expectedVersion: initial.version });
  assert.deepEqual(pending.closes, [{ code: 4403, reason: "authentication required" }]);
  assert.equal(pending.deserializeAttachment().authenticated, false);
  assert.deepEqual(pending.messages, []);

  for (const [role, token] of [["host", GUEST_TOKEN], ["guest", HOST_TOKEN], ["host", "short"]]) {
    const claimant = openSocket(sockets);
    await sendCommand(draft, claimant, { type: "hello", role, token });
    assert.deepEqual(claimant.closes, [{ code: 4403, reason: "invalid seat token" }]);
    assert.equal(claimant.deserializeAttachment().authenticated, false);
    assert.deepEqual(claimant.messages, []);
  }
  assert.deepEqual(host.closes, []);
  assert.deepEqual(guest.closes, []);
  assert.deepEqual(await storage.get("room"), initial);

  const replacement = openSocket(sockets);
  await sendCommand(draft, replacement, { type: "hello", role: "host", token: HOST_TOKEN });
  assert.deepEqual(host.closes, [{ code: 4001, reason: "seat replaced" }]);
  assert.deepEqual(guest.closes, []);
  assert.deepEqual(replacement.closes, []);
  assert.equal(replacement.deserializeAttachment().role, "host");
  assert.equal(replacement.deserializeAttachment().authenticated, true);
  assert.equal(replacement.messages.at(-1).room.version, initial.version);
  assert.deepEqual(await storage.get("room"), initial);
});

test("the 50th spectator joins and the next leaves the room unchanged", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const initial = await storage.get("room");
  for (let count = 0; count < 49; count++) openSocket(sockets, "spectator");
  openSocket(sockets, "host");
  openSocket(sockets, "guest");

  const last = openSocket(sockets);
  await sendCommand(draft, last, { type: "hello", role: "spectator" });
  assert.deepEqual(last.closes, []);
  assert.equal(last.deserializeAttachment().authenticated, true);
  assert.equal(last.messages.at(-1)?.room.version, initial.version);

  const excess = openSocket(sockets);
  await sendCommand(draft, excess, { type: "hello", role: "spectator" });
  assert.deepEqual(excess.closes, [{ code: 4429, reason: "spectator limit" }]);
  assert.equal(excess.deserializeAttachment().authenticated, false);
  assert.deepEqual(excess.messages, []);
  assert.equal(sockets.filter((ws) => ws.deserializeAttachment().role === "spectator").length, 50);
  assert.deepEqual(await storage.get("room"), initial);
});

test("40 messages fit one socket window and its exact end starts a fresh window", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
  const { draft, sockets } = await seedDraftRoom();
  const limited = openSocket(sockets, "host");
  const resets = openSocket(sockets, "guest");
  for (let count = 0; count < 40; count++) {
    await sendCommand(draft, limited, { type: "ping" });
    await sendCommand(draft, resets, { type: "ping" });
  }
  for (const ws of [limited, resets]) {
    assert.equal(ws.messages.length, 40);
    assert.deepEqual(ws.messages.at(-1), { type: "pong", at: FIXED_NOW });
    assert.deepEqual(ws.closes, []);
  }

  t.mock.timers.setTime(FIXED_NOW + 9_999);
  await sendCommand(draft, limited, { type: "ping" });
  assert.equal(limited.messages.length, 40);
  assert.deepEqual(limited.closes, [{ code: 4429, reason: "rate limited" }]);

  t.mock.timers.setTime(FIXED_NOW + 10_000);
  await sendCommand(draft, resets, { type: "ping" });
  assert.equal(resets.messages.length, 41);
  assert.deepEqual(resets.messages.at(-1), { type: "pong", at: FIXED_NOW + 10_000 });
  assert.equal(resets.deserializeAttachment().count, 1);
  assert.deepEqual(resets.closes, []);
});

for (const [label, character] of [["ASCII", "a"], ["multibyte", "😀"]]) {
  test(`${label} socket messages are bounded by 2048 UTF-16 code units`, async () => {
    const { draft, sockets } = await seedDraftRoom();
    const ws = openSocket(sockets, "host");
    const prefix = '{"type":"ping","padding":"';
    const suffix = '"}';
    const paddingLength = 2048 - prefix.length - suffix.length;
    const padding = character.repeat(Math.floor(paddingLength / character.length)).padEnd(paddingLength, "a");
    const limit = prefix + padding + suffix;
    const excess = prefix + padding + "a" + suffix;
    assert.equal(limit.length, 2048);
    assert.equal(excess.length, 2049);

    await draft.webSocketMessage(ws, limit);
    assert.equal(ws.messages.at(-1)?.type, "pong");
    assert.deepEqual(ws.closes, []);

    await draft.webSocketMessage(ws, excess);
    assert.equal(ws.messages.length, 1);
    assert.deepEqual(ws.closes, [{ code: 4400, reason: "invalid message" }]);
  });
}

test("captain moves increment the version and reject stale commands and reused heroes", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
  const { draft, storage, host, guest } = await startDraft();
  const initial = await storage.get("room");
  assert.equal(initial.status, "drafting");
  assert.equal(initial.turnDeadlineAt, FIXED_NOW + 30_000);
  assert.equal(storage.alarmAt, initial.turnDeadlineAt);

  t.mock.timers.setTime(FIXED_NOW + 100);
  await sendCommand(draft, host, { type: "action", expectedVersion: initial.version, heroId: "abrams" });
  const advanced = await storage.get("room");
  assert.equal(advanced.version, initial.version + 1);
  assert.equal(advanced.currentStep, 1);
  assert.deepEqual(advanced.bans.A, ["abrams"]);
  assert.equal(advanced.turnStartedAt, FIXED_NOW + 100);
  assert.equal(advanced.turnDeadlineAt, FIXED_NOW + 30_100);
  assert.equal(storage.alarmAt, advanced.turnDeadlineAt);
  for (const ws of [host, guest]) {
    assert.equal(ws.messages.at(-1).type, "state");
    assert.equal(ws.messages.at(-1).room.version, advanced.version);
    assert.deepEqual(ws.messages.at(-1).room.bans, advanced.bans);
  }

  const beforeReplay = guest.messages.length;
  await sendCommand(draft, guest, { type: "action", expectedVersion: initial.version, heroId: "haze" });
  assert.equal(guest.messages.length, beforeReplay + 1);
  assert.equal(guest.messages.at(-1).type, "state");
  assert.equal(guest.messages.at(-1).room.version, advanced.version);
  assert.deepEqual(await storage.get("room"), advanced);

  await sendCommand(draft, guest, { type: "action", expectedVersion: advanced.version, heroId: "abrams" });
  assert.equal(guest.messages.at(-1).error, "Этот герой уже выбран или забанен");
  assert.deepEqual(await storage.get("room"), advanced);
});

for (const offset of [0, 1]) {
  test(`deadline notification advances the current ban ${offset ? "after" : "at"} the deadline`, async (t) => {
    t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
    const { draft, storage, host, guest } = await startDraft();
    const initial = await storage.get("room");
    const command = { type: "deadline", expectedVersion: initial.version };
    const priorMessageCount = host.messages.length;

    t.mock.timers.setTime(initial.turnDeadlineAt - 1);
    await sendCommand(draft, host, command);
    assert.deepEqual(await storage.get("room"), initial);
    assert.equal(host.messages.length, priorMessageCount);

    const now = initial.turnDeadlineAt + offset;
    t.mock.timers.setTime(now);
    await sendCommand(draft, host, command);
    const advanced = await storage.get("room");
    assert.equal(advanced.currentStep, 1);
    assert.equal(advanced.version, initial.version + 1);
    assert.deepEqual(advanced.bans.A, ["abrams"]);
    assert.equal(advanced.timedOut, undefined);
    assert.equal(advanced.turnDeadlineAt, now + 30_000);
    assert.equal(storage.alarmAt, advanced.turnDeadlineAt);
    for (const ws of [host, guest]) {
      assert.equal(ws.messages.at(-1).type, "state");
      assert.equal(ws.messages.at(-1).room.version, advanced.version);
      assert.deepEqual(ws.messages.at(-1).room.bans, advanced.bans);
    }

    t.mock.timers.setTime(advanced.turnDeadlineAt);
    const beforeReplay = host.messages.length;
    await sendCommand(draft, host, command);
    assert.equal(host.messages.length, beforeReplay + 1);
    assert.equal(host.messages.at(-1).type, "state");
    assert.equal(host.messages.at(-1).room.version, advanced.version);
    assert.deepEqual(await storage.get("room"), advanced);
  });
}

test("starting a turn schedules expiry when the room has less than one turn left", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
  const { draft, storage, sockets } = await seedDraftRoom();
  const initial = await storage.get("room");
  assert.equal(storage.alarmAt, initial.expiresAt);
  const host = openSocket(sockets, "host");
  const guest = openSocket(sockets, "guest");

  t.mock.timers.setTime(initial.expiresAt - 1_000);
  await sendCommand(draft, host, { type: "ready", expectedVersion: initial.version });
  await sendCommand(draft, guest, { type: "ready", expectedVersion: initial.version + 1 });
  const active = await storage.get("room");
  assert.equal(active.status, "drafting");
  assert.equal(active.turnDeadlineAt, initial.expiresAt + 29_000);
  assert.equal(storage.alarmAt, initial.expiresAt);
});

test("a manual action at the deadline applies the automatic move", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
  const { draft, storage, host } = await startDraft();
  const active = await storage.get("room");
  t.mock.timers.setTime(active.turnDeadlineAt);
  await sendCommand(draft, host, { type: "action", expectedVersion: active.version, heroId: "haze" });
  const advanced = await storage.get("room");
  assert.equal(advanced.version, active.version + 1);
  assert.deepEqual(advanced.bans.A, ["abrams"]);
  assert.deepEqual(host.messages.at(-1)?.room.bans.A, ["abrams"]);
});

test("an alarm advances one move without clients and schedules the earlier room expiry", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
  const { draft, storage, sockets } = await startDraft();
  const before = await storage.get("room");
  sockets.length = 0;
  t.mock.timers.setTime(before.turnDeadlineAt);
  storage.alarmAt = null;

  await draft.alarm();
  const advanced = await storage.get("room");
  assert.equal(advanced.currentStep, 1);
  assert.equal(advanced.version, before.version + 1);
  assert.deepEqual(advanced.bans, { A: ["abrams"], B: [] });
  assert.equal(advanced.turnDeadlineAt, before.turnDeadlineAt + 30_000);
  assert.equal(storage.alarmAt, advanced.turnDeadlineAt);

  advanced.expiresAt = before.turnDeadlineAt + 1_000;
  await storage.put("room", advanced);
  storage.alarmAt = null;
  await draft.alarm();
  assert.deepEqual(await storage.get("room"), advanced);
  assert.equal(storage.alarmAt, advanced.expiresAt);
});

test("the last move broadcasts completion and an expiry alarm deletes the room", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: FIXED_NOW });
  const rules = buildRules("standard", 30, { teamSize: 2, banCount: 0, sequence: createDefaultSequence(2, 0, "A") });
  const { draft, storage, host, guest } = await startDraft(rules);
  const initial = await storage.get("room");
  const heroes = ["abrams", "haze", "bebop", "dynamo"];
  for (const [index, step] of rules.sequence.entries()) {
    const room = await storage.get("room");
    await sendCommand(draft, step.side === "A" ? host : guest, {
      type: "action", heroId: heroes[index], expectedVersion: room.version
    });
    assert.equal((await storage.get("room")).currentStep, index + 1);
  }
  const completed = await storage.get("room");
  assert.equal(completed.version, initial.version + rules.sequence.length);
  assert.equal(completed.status, "completed");
  assert.equal(completed.turnDeadlineAt, null);
  assert.deepEqual(completed.picks, { A: ["abrams", "dynamo"], B: ["haze", "bebop"] });
  assert.equal(completed.expiresAt, FIXED_NOW + 15 * 60_000);
  assert.equal(storage.alarmAt, completed.expiresAt);
  for (const ws of [host, guest]) {
    assert.equal(ws.messages.at(-1).room.version, completed.version);
    assert.equal(ws.messages.at(-1).room.status, "completed");
    assert.equal(ws.messages.at(-1).room.turnDeadlineAt, null);
    assert.deepEqual(ws.messages.at(-1).room.picks, completed.picks);
  }

  t.mock.timers.setTime(completed.expiresAt - 1);
  await draft.alarm();
  assert.deepEqual(await storage.get("room"), completed);
  assert.equal(storage.alarmAt, completed.expiresAt);
  assert.deepEqual(host.closes, []);
  assert.deepEqual(guest.closes, []);

  t.mock.timers.setTime(completed.expiresAt);
  await draft.alarm();
  assert.equal(await storage.get("room"), undefined);
  for (const ws of [host, guest]) assert.deepEqual(ws.closes, [{ code: 4404, reason: "room expired" }]);
  await draft.alarm();
  assert.equal(await storage.get("room"), undefined);
});

test("spectators cannot trigger the automatic deadline action", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const spectator = new FakeSocket({ role: "spectator", authenticated: true, count: 0, windowStartedAt: Date.now() });
  sockets.push(spectator);
  const room = await storage.get("room");
  room.status = "drafting";
  room.turnStartedAt = Date.now() - 31_000;
  room.turnDeadlineAt = Date.now() - 1;
  await storage.put("room", room);

  await draft.webSocketMessage(spectator, JSON.stringify({ type: "deadline", expectedVersion: room.version }));
  const unchanged = await storage.get("room");
  assert.equal(unchanged.currentStep, 0);
  assert.equal(spectator.messages.at(-1).type, "error");
});
