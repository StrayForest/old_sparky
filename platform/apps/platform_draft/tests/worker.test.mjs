import assert from "node:assert/strict";
import { readdir } from "node:fs/promises";
import test from "node:test";

import { requireCandidateHeroes } from "../candidate-heroes.mjs";
import worker, { DraftRoom } from "../worker.js";
import { advanceLobbyIntent, buildRules } from "../public/draft-core.js";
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

  async get(key) { return this.values.get(key); }
  async put(key, value) { this.values.set(key, structuredClone(value)); }
  async setAlarm(value) { this.alarmAt = value; }
  async deleteAll() { this.values.clear(); }
}

class FakeSocket {
  constructor(attachment) {
    this.attachment = attachment;
    this.messages = [];
    this.bufferedAmount = 0;
  }

  serializeAttachment(value) { this.attachment = value; }
  deserializeAttachment() { return this.attachment; }
  send(value) { this.messages.push(JSON.parse(value)); }
  close() {}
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

async function seedDraftRoom() {
  const environment = makeDraftRoomContext();
  const draft = new DraftRoom(environment.ctx, {});
  await draft.create(new Request("https://draft-room.internal/create", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      rules: buildRules("standard", 30),
      teamNames: { A: "Команда A", B: "Команда B" },
      hostToken: "host-token-12345678901234567890",
      guestToken: "guest-token-12345678901234567890"
    })
  }));
  return { ...environment, draft };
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

  await draft.webSocketMessage(host, JSON.stringify({ type: "team-name", expectedVersion: 1, name: "Alpha" }));
  let room = await storage.get("room");
  assert.equal(room.status, "waiting");
  assert.equal(room.teamNames.A, "Alpha");

  await draft.webSocketMessage(host, JSON.stringify({ type: "team-name", expectedVersion: 2, name: "1234567890123456" }));
  room = await storage.get("room");
  assert.equal(room.teamNames.A, "Alpha");
  assert.equal(host.messages.at(-1).error, "Название команды слишком длинное");

  await draft.webSocketMessage(host, JSON.stringify({ type: "ready", expectedVersion: 2 }));
  room = await storage.get("room");
  assert.equal(room.status, "waiting");
  assert.deepEqual(room.ready, { A: true, B: false });

  await draft.webSocketMessage(host, JSON.stringify({ type: "team-name", expectedVersion: 3, name: "Locked" }));
  room = await storage.get("room");
  assert.equal(room.teamNames.A, "Alpha");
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

test("ready lobby starts after a captain reconnects", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const host = new FakeSocket({ role: "host", authenticated: true, count: 0, windowStartedAt: Date.now() });
  const guest = new FakeSocket({ role: "guest", authenticated: true, count: 0, windowStartedAt: Date.now() });
  sockets.push(host);

  await draft.webSocketMessage(host, JSON.stringify({ type: "ready", expectedVersion: 1 }));
  sockets.splice(sockets.indexOf(host), 1);
  sockets.push(guest);
  await draft.webSocketMessage(guest, JSON.stringify({ type: "ready", expectedVersion: 2 }));
  let room = await storage.get("room");
  assert.equal(room.status, "waiting");
  assert.deepEqual(room.ready, { A: true, B: true });

  const reconnectedHost = new FakeSocket({ role: "pending", authenticated: false, count: 0, windowStartedAt: Date.now() });
  sockets.push(reconnectedHost);
  await draft.authenticateSocket(
    reconnectedHost,
    { role: "host", token: "host-token-12345678901234567890" },
    reconnectedHost.deserializeAttachment()
  );
  room = await storage.get("room");
  assert.equal(room.status, "drafting");
  assert.ok(room.turnStartedAt);
});

test("expired online turn automatically applies the current ban", async () => {
  const { draft, storage, sockets } = await seedDraftRoom();
  const host = new FakeSocket({ role: "host", authenticated: true, count: 0, windowStartedAt: Date.now() });
  sockets.push(host);
  const room = await storage.get("room");
  room.status = "drafting";
  room.turnStartedAt = Date.now() - 31_000;
  room.turnDeadlineAt = Date.now() - 1;
  await storage.put("room", room);

  await draft.webSocketMessage(host, JSON.stringify({ type: "deadline", expectedVersion: room.version }));
  const advanced = await storage.get("room");
  assert.equal(advanced.currentStep, 1);
  assert.deepEqual(advanced.bans.A, ["abrams"]);
  assert.equal(advanced.timedOut, undefined);
  assert.ok(advanced.turnDeadlineAt > Date.now());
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
