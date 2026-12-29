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
const draftOwnerReadme = await readFile(new URL("../README.md", import.meta.url), "utf8");
const draftOwnerGuide = await readFile(new URL("../AGENTS.md", import.meta.url), "utf8");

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
  assert.match(runtimeAcceptanceSource, /requireCandidateHeroes\(rosterPayload\.heroes, entries, expectedHeroBase\)/u);
  assert.match(runtimeAcceptanceSource, /method: "POST"/u);
  assert.match(runtimeAcceptanceSource, /Draft candidate room creation response violates its bounded contract/u);
  assert.doesNotMatch(runtimeAcceptanceSource, /"deploy"|"--remote"/u);
  assert.match(runtimeAcceptanceSource, /await rm\(taskRoot, \{ recursive: true \}\)/u);
});

test("only a successful exact-source dev security run can publish Draft", () => {
  const detectStart = workflowSource.indexOf("  detect-release:");
  const buildStart = workflowSource.indexOf("  build-release:", detectStart);
  const detectRelease = workflowSource.slice(detectStart, buildStart);

  assert.doesNotMatch(workflowSource, /workflow_dispatch/u);
  assert.match(detectRelease, /github\.event_name == 'workflow_run'/u);
  assert.match(detectRelease, /workflow_run\.conclusion == 'success'/u);
  assert.match(detectRelease, /workflow_run\.event == 'push'/u);
  assert.match(detectRelease, /workflow_run\.head_branch == 'dev'/u);
  assert.match(detectRelease, /SOURCE_RUN_WORKFLOW.*platform-security\.yml/u);
  assert.match(detectRelease, /target_sha="\$WORKFLOW_TARGET_SHA"/u);
  assert.doesNotMatch(detectRelease, /GITHUB_REF|workflow_dispatch/u);
  assert.match(detectRelease, /git ls-remote --exit-code origin refs\/heads\/dev/u);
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
  assert.match(cdnCheck, /heroes\/manifest\.json/u);
  assert.match(cdnCheck, /expected_size/u);
  assert.match(cdnCheck, /--max-filesize "\$max_download_size"/u);
  assert.match(cdnCheck, /stat --format='%s' "\$output"/u);
  assert.match(cdnCheck, /curl -q .*--proto '=https'/su);
  assert.doesNotMatch(cdnCheck, /--location|--netrc|--user|Authorization/u);
  assert.match(assetGeneratorSource, /manifest_digest = hashlib\.sha256/u);
  assert.match(assetGeneratorSource, /for name, payload, source in sorted\(assets\)/u);
  assert.match(buildSource, /\[0-9a-f\]\{64\}/u);
});

test("post-activation Draft smoke is read-only and old hero prefixes are preserved", () => {
  const smokeStart = workflowSource.indexOf("- name: Read-only smoke-check Draft page, assets and CDN");
  assert.ok(smokeStart >= 0);
  const postActivationSmoke = workflowSource.slice(smokeStart);

  assert.match(postActivationSmoke, /curl/u);
  assert.match(postActivationSmoke, /local expected_size max_download_size/u);
  assert.match(postActivationSmoke, /expected_size="\$\(stat --format='%s' "\$expected"\)"/u);
  assert.match(postActivationSmoke, /--max-filesize "\$max_download_size"/u);
  assert.match(postActivationSmoke, /received_size.*expected_size/su);
  assert.match(postActivationSmoke, /curl -q .*--proto '=https'/su);
  assert.doesNotMatch(postActivationSmoke, /--location|--netrc|--user|Authorization/u);
  assert.doesNotMatch(postActivationSmoke, /--request\s+POST|-X\s+POST|--data(?:-raw)?/iu);
  assert.doesNotMatch(workflowSource, /r2 object delete/u);
  assert.match(workflowSource, /Draft hero CDN/u);
  assert.match(workflowSource, /HERO_ASSET_VERSION/u);
});

test("post-activation failure recovery is read-only triage plus a reviewed forward fix", () => {
  assert.match(workflowSource, /Record validated Draft candidate identity/u);
  for (const identity of ["target_sha", "build_run", "attempt", "bundle_digest", "hero_asset_version"]) {
    assert.ok(draftOwnerReadme.includes(identity));
  }
  assert.match(draftOwnerReadme, /candidate remains active/u);
  assert.match(draftOwnerReadme, /reviewed forward fix committed to `dev`/u);
  assert.match(draftOwnerReadme, /fresh exact-SHA\s+`Platform security and build` success/u);
  assert.match(draftOwnerReadme, /There is no\s+manual Draft dispatch, direct Wrangler rollback or CLI deployment recovery/u);
  assert.match(draftOwnerReadme, /Do not change Durable Object migrations/u);
  assert.match(draftOwnerReadme, /cleanup failure fails the build/u);
  assert.match(draftOwnerReadme, /Do not delete versioned R2 objects/u);
  assert.match(draftOwnerGuide, /leaves that candidate active and fails the\s+workflow/u);
});
