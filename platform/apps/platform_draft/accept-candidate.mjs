import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { access, cp, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { join, resolve } from "node:path";

const [bundleArgument, wranglerArgument, runnerTempArgument] = process.argv.slice(2);

if (process.env.GITHUB_ACTIONS !== "true") {
  throw new Error("Draft candidate runtime acceptance is restricted to hosted GitHub Actions");
}
if (!bundleArgument || !wranglerArgument || !runnerTempArgument) {
  throw new Error("Draft candidate runtime acceptance arguments are incomplete");
}
const bundleRoot = resolve(bundleArgument);
const wranglerCli = resolve(wranglerArgument);
const taskTempRoot = resolve(runnerTempArgument);
const taskRoot = await mkdtemp(join(taskTempRoot, "draft-candidate-acceptance-"));
const localRoot = join(taskRoot, "worker");
const localState = join(taskRoot, "state");
let wranglerProcess;
let wranglerOutput = "";

function requireCondition(condition, message) {
  if (!condition) throw new Error(message);
}

function appendOutput(chunk) {
  wranglerOutput = `${wranglerOutput}${chunk}`.slice(-12000);
}

async function allocatePort() {
  const server = createServer();
  await new Promise((resolveListen, rejectListen) => {
    server.once("error", rejectListen);
    server.listen(0, "127.0.0.1", resolveListen);
  });
  const address = server.address();
  requireCondition(address && typeof address === "object", "Cannot allocate local Draft acceptance port");
  await new Promise((resolveClose, rejectClose) => {
    server.close((error) => error ? rejectClose(error) : resolveClose());
  });
  return address.port;
}

async function waitForLocalWorker(baseUrl) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    if (wranglerProcess.exitCode !== null) {
      throw new Error("Pinned Wrangler exited before local Draft candidate was ready");
    }
    try {
      const response = await fetch(`${baseUrl}/draft`, { signal: AbortSignal.timeout(1000) });
      if (response.status === 200) return;
    } catch {
      // The local workerd server is still starting.
    }
    await new Promise((resolveDelay) => setTimeout(resolveDelay, 500));
  }
  throw new Error("Pinned Wrangler did not start the local Draft candidate in time");
}

async function requireExactAsset(baseUrl, route, candidatePath) {
  const response = await fetch(`${baseUrl}${route}`, { signal: AbortSignal.timeout(3000) });
  requireCondition(response.status === 200, `Local Draft candidate asset failed: ${route}`);
  const actual = Buffer.from(await response.arrayBuffer());
  const expected = await readFile(candidatePath);
  requireCondition(actual.equals(expected), `Local Draft candidate asset bytes changed: ${route}`);
}

async function stopWrangler() {
  if (!wranglerProcess || wranglerProcess.pid === undefined || wranglerProcess.exitCode !== null) return;
  const exited = once(wranglerProcess, "exit");
  try {
    process.kill(-wranglerProcess.pid, "SIGTERM");
  } catch {
    wranglerProcess.kill("SIGTERM");
  }
  let timeout;
  const stopped = await Promise.race([
    exited.then(() => true),
    new Promise((resolveDelay) => {
      timeout = setTimeout(() => resolveDelay(false), 5000);
    })
  ]);
  clearTimeout(timeout);
  if (stopped) return;
  try {
    process.kill(-wranglerProcess.pid, "SIGKILL");
  } catch {
    wranglerProcess.kill("SIGKILL");
  }
  await exited;
}

let failure;
try {
  const manifestPath = join(bundleRoot, "heroes", "manifest.json");
  const manifest = JSON.parse(await readFile(manifestPath, "utf8"));
  const entries = manifest.files;
  requireCondition(
    manifest.schema === 1 && /^[0-9a-f]{64}$/u.test(manifest.version) && Array.isArray(entries) && entries.length >= 30,
    "Draft candidate hero manifest is invalid"
  );
  const canonicalEntries = entries.map(({ name, size, sha256 }) => ({ name, sha256, size }));
  const computedVersion = createHash("sha256").update(JSON.stringify(canonicalEntries)).digest("hex");
  requireCondition(computedVersion === manifest.version, "Draft candidate hero manifest digest is invalid");
  const expectedNames = new Set(["manifest.json"]);
  for (const entry of entries) {
    requireCondition(
      typeof entry.name === "string" && /^[a-z0-9-]+\.webp$/u.test(entry.name) &&
      Number.isSafeInteger(entry.size) && entry.size > 0 && /^[0-9a-f]{64}$/u.test(entry.sha256),
      "Draft candidate hero manifest entry is invalid"
    );
    expectedNames.add(entry.name);
    const payload = await readFile(join(bundleRoot, "heroes", entry.name));
    requireCondition(
      payload.byteLength === entry.size && createHash("sha256").update(payload).digest("hex") === entry.sha256,
      "Draft candidate hero bytes do not match their manifest"
    );
  }
  const actualNames = new Set(await readdir(join(bundleRoot, "heroes")));
  requireCondition(
    actualNames.size === expectedNames.size && [...expectedNames].every((name) => actualNames.has(name)),
    "Draft candidate hero directory contains a missing or unexpected file"
  );

  const expectedHeroBase = `https://cdn.old-sparky.com/draft/heroes/${manifest.version}`;
  const staticHeroes = await readFile(join(bundleRoot, "dist", "draft", "heroes.js"), "utf8");
  const bundledHeroes = await readFile(join(bundleRoot, "public", "heroes.js"), "utf8");
  requireCondition(staticHeroes === bundledHeroes, "Draft browser and Worker hero rosters differ");
  requireCondition(staticHeroes.includes(expectedHeroBase), "Draft bundle does not reference its hero asset digest");

  const config = JSON.parse(await readFile(join(bundleRoot, "wrangler.jsonc"), "utf8"));
  requireCondition(config.assets?.binding === "ASSETS", "Draft candidate Static Assets binding is missing");
  requireCondition(
    config.durable_objects?.bindings?.some((binding) => binding.name === "DRAFT_ROOMS" && binding.class_name === "DraftRoom") &&
    config.migrations?.some((migration) => migration.new_sqlite_classes?.includes("DraftRoom")),
    "Draft candidate Durable Object binding or migration is missing"
  );
  config.name = "old-sparky-draft-local-acceptance";
  delete config.routes;
  config.vars = { ...config.vars, GAME_ASSETS_URL: "" };

  await mkdir(join(localRoot, "public"), { recursive: true, mode: 0o700 });
  await mkdir(join(localRoot, "dist"), { recursive: true, mode: 0o700 });
  await cp(join(bundleRoot, "worker.js"), join(localRoot, "worker.js"));
  await cp(join(bundleRoot, "public", "draft-core.js"), join(localRoot, "public", "draft-core.js"));
  await cp(join(bundleRoot, "public", "heroes.js"), join(localRoot, "public", "heroes.js"));
  await cp(join(bundleRoot, "dist", "draft"), join(localRoot, "dist", "draft"), { recursive: true });
  await writeFile(join(localRoot, "wrangler.jsonc"), `${JSON.stringify(config, null, 2)}\n`, { mode: 0o600 });
  await access(wranglerCli);

  const port = await allocatePort();
  const baseUrl = `http://127.0.0.1:${port}`;
  const childEnv = {
    PATH: process.env.PATH || "",
    HOME: taskRoot,
    TMPDIR: taskRoot,
    XDG_CONFIG_HOME: taskRoot,
    XDG_CACHE_HOME: join(taskRoot, "cache"),
    CLOUDFLARE_API_TOKEN: "",
    CLOUDFLARE_ACCOUNT_ID: "",
    CF_API_TOKEN: "",
    WRANGLER_SEND_METRICS: "false",
    CI: "true"
  };
  wranglerProcess = spawn(process.execPath, [
    wranglerCli,
    "dev",
    "--local",
    "--config",
    join(localRoot, "wrangler.jsonc"),
    "--ip",
    "127.0.0.1",
    "--port",
    String(port),
    "--persist-to",
    localState,
    "--log-level",
    "error"
  ], {
    cwd: localRoot,
    env: childEnv,
    stdio: ["ignore", "pipe", "pipe"],
    detached: process.platform !== "win32"
  });
  wranglerProcess.on("error", appendOutput);
  wranglerProcess.stdout.on("data", appendOutput);
  wranglerProcess.stderr.on("data", appendOutput);

  await waitForLocalWorker(baseUrl);
  await requireExactAsset(baseUrl, "/draft", join(bundleRoot, "dist", "draft", "index.html"));
  await requireExactAsset(baseUrl, "/draft/app.js", join(bundleRoot, "dist", "draft", "app.js"));
  await requireExactAsset(baseUrl, "/draft/heroes.js", join(bundleRoot, "dist", "draft", "heroes.js"));

  const rosterResponse = await fetch(`${baseUrl}/draft/api/heroes`, { signal: AbortSignal.timeout(5000) });
  requireCondition(rosterResponse.status === 200, "Draft candidate hero API failed in local runtime");
  const rosterPayload = await rosterResponse.json();
  requireCondition(Array.isArray(rosterPayload.heroes) && rosterPayload.heroes.length >= 30, "Draft candidate hero roster is incomplete");
  const assetNames = new Set(entries.map((entry) => entry.name));
  for (const hero of rosterPayload.heroes) {
    if (hero.id === "baba") continue;
    requireCondition(
      typeof hero.image === "string" && hero.image.startsWith(`${expectedHeroBase}/`) && assetNames.has(`${hero.id}.webp`),
      "Draft candidate fallback roster points outside its verified asset prefix"
    );
  }

  const createResponse = await fetch(`${baseUrl}/draft/api/rooms`, {
    method: "POST",
    headers: {
      Origin: baseUrl,
      "content-type": "application/json"
    },
    body: JSON.stringify({ presetId: "6v6-no-bans", timerSeconds: 30 }),
    signal: AbortSignal.timeout(5000)
  });
  requireCondition(createResponse.status === 201, "Draft candidate room creation failed in local Durable Object runtime");
  const roomCredentials = await createResponse.json();
  requireCondition(
    typeof roomCredentials.roomCode === "string" && /^[A-Za-z0-9_-]{6,32}$/u.test(roomCredentials.roomCode) &&
    typeof roomCredentials.hostToken === "string" && roomCredentials.hostToken.length >= 20 && roomCredentials.hostToken.length <= 256 &&
    typeof roomCredentials.guestToken === "string" && roomCredentials.guestToken.length >= 20 && roomCredentials.guestToken.length <= 256 &&
    roomCredentials.hostToken !== roomCredentials.guestToken,
    "Draft candidate room creation response violates its bounded contract"
  );

} catch (error) {
  failure = error;
} finally {
  try {
    await stopWrangler();
  } catch (error) {
    failure ||= error;
  }
  try {
    await rm(taskRoot, { recursive: true });
    await access(taskRoot).then(
      () => { failure ||= new Error("Draft candidate acceptance scratch was not removed"); },
      (error) => { if (error?.code !== "ENOENT") failure ||= error; }
    );
  } catch (error) {
    failure ||= error;
  }
}

if (failure) {
  console.error(`Draft candidate runtime acceptance failed: ${failure.message || "unknown failure"}`);
  if (wranglerOutput) console.error(wranglerOutput);
  process.exitCode = 1;
} else {
  console.log("Draft candidate runtime acceptance passed: local Worker, Static Assets, hero API and Durable Object room-creation contract.");
}
