import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const workflowSource = await readFile(
  new URL("../../../../.github/workflows/platform-draft-cloudflare.yml", import.meta.url),
  "utf8"
);
const runtimeAcceptanceSource = await readFile(new URL("../accept-candidate.mjs", import.meta.url), "utf8");
const buildSource = await readFile(new URL("../build-assets.mjs", import.meta.url), "utf8");
const assetGeneratorSource = await readFile(
  new URL("../../../tools/sync_draft_hero_assets.py", import.meta.url),
  "utf8"
);

test("the exact Draft bundle passes local room acceptance before artifact handoff", () => {
  const buildStart = workflowSource.indexOf("  build-release:");
  const releaseStart = workflowSource.indexOf("  release:", buildStart);
  const buildJob = workflowSource.slice(buildStart, releaseStart);
  const acceptance = buildJob.indexOf("- name: Accept exact Draft candidate with local Worker, Assets and Durable Objects");
  const uploadBundle = buildJob.indexOf("- name: Upload digest-bound Draft bundle");

  assert.ok(buildStart >= 0 && releaseStart > buildStart);
  assert.ok(acceptance >= 0 && uploadBundle > acceptance);
  assert.match(buildJob, /accept-candidate\.mjs/u);
  assert.match(runtimeAcceptanceSource, /GITHUB_ACTIONS !== "true"/u);
  assert.match(runtimeAcceptanceSource, /"dev",\s*"--local"/u);
  assert.match(runtimeAcceptanceSource, /GAME_ASSETS_URL: ""/u);
  assert.match(runtimeAcceptanceSource, /method: "POST"/u);
  assert.match(runtimeAcceptanceSource, /Draft candidate room creation response violates its bounded contract/u);
  assert.doesNotMatch(runtimeAcceptanceSource, /"deploy"|"--remote"/u);
  assert.match(runtimeAcceptanceSource, /await rm\(taskRoot, \{ recursive: true \}\)/u);
});

test("content-versioned hero objects are validated before Worker activation", () => {
  const credentialStep = workflowSource.indexOf("- name: Require Cloudflare deployment credentials");
  const uploadStep = workflowSource.indexOf("- name: Upload immutable hero thumbnails to existing R2 bucket");
  const cdnStep = workflowSource.indexOf("- name: Verify every candidate hero object through the CDN before Worker activation");
  const deployStep = workflowSource.indexOf("- name: Deploy Worker, Static Assets and Durable Object");

  assert.ok(credentialStep >= 0 && uploadStep > credentialStep && cdnStep > uploadStep && deployStep > cdnStep);
  const upload = workflowSource.slice(uploadStep, cdnStep);
  const cdnCheck = workflowSource.slice(cdnStep, deployStep);
  assert.match(upload, /draft\/heroes\/\$\{HERO_ASSET_VERSION\}\/\$\{name\}/u);
  assert.match(cdnCheck, /https:\/\/cdn\.old-sparky\.com\/draft\/heroes\/\$\{HERO_ASSET_VERSION\}/u);
  assert.match(cdnCheck, /cmp --silent "\$output" "\$file"/u);
  assert.match(assetGeneratorSource, /manifest_digest = hashlib\.sha256/u);
  assert.match(assetGeneratorSource, /for name, payload, source in sorted\(assets\)/u);
  assert.match(buildSource, /\[0-9a-f\]\{64\}/u);
});

test("post-activation Draft smoke is read-only and old hero prefixes are preserved", () => {
  const smokeStart = workflowSource.indexOf("- name: Read-only smoke-check Draft page, assets and CDN");
  assert.ok(smokeStart >= 0);
  const postActivationSmoke = workflowSource.slice(smokeStart);

  assert.match(postActivationSmoke, /curl/u);
  assert.doesNotMatch(postActivationSmoke, /--request\s+POST|-X\s+POST|--data(?:-raw)?/iu);
  assert.doesNotMatch(workflowSource, /r2 object delete/u);
  assert.match(workflowSource, /Draft hero CDN/u);
  assert.match(workflowSource, /HERO_ASSET_VERSION/u);
});
