"use strict";

/* eslint @typescript-eslint/no-require-imports: "off" -- Node contract tests run as CommonJS. */

const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const Reporter = require("./web-hermetic-smoke-summary.cjs");
const root = fs.mkdtempSync(path.join(os.tmpdir(), "web-smoke-summary-contract-"));
try {
  const output = path.join(root, "summary.json");
  const reporter = new Reporter({}, {
    GITHUB_SHA: "a".repeat(40),
    GITHUB_RUN_ID: "123456",
    GITHUB_RUN_ATTEMPT: "2",
    RUNNER_TEMP: root,
    PLATFORM_WEB_HERMETIC_SMOKE_SHARD: "desktop-mobile",
    PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS: "desktop,mobile-layout",
    PLATFORM_WEB_HERMETIC_SMOKE_SUMMARY: output
  });
  const tests = [
    { id: "test-a", parent: { project: () => ({ name: "desktop" }) }, expectedStatus: "passed", title: "private test name" },
    { id: "test-b", parent: { project: () => ({ name: "desktop" }) }, expectedStatus: "passed", title: "private skipped test" },
    { id: "test-c", parent: { project: () => ({ name: "mobile-layout" }) }, expectedStatus: "passed", title: "private test name" }
  ];
  reporter.onBegin({}, { allTests: () => tests });
  reporter.onTestEnd(tests[0], { status: "passed", retry: 0 });
  reporter.onTestEnd(tests[1], { status: "skipped", retry: 0 });
  reporter.onTestEnd(tests[2], { status: "passed", retry: 0 });
  reporter.onEnd({ status: "passed" });
  const summary = JSON.parse(fs.readFileSync(output, "utf8"));
  assert.deepEqual(summary.identity, {
    schema: 1,
    source_sha: "a".repeat(40),
    run_id: "123456",
    run_attempt: "2"
  });
  assert.deepEqual(summary.expected_projects, ["desktop", "mobile-layout"]);
  assert.equal(summary.status, "success");
  assert.equal(summary.expected_test_count, 3);
  assert.equal(summary.executed_test_count, 3);
  assert.deepEqual(summary.projects, {
    desktop: { total: 2, passed: 1, skipped: 1, failed: 0, flaky: 0 },
    "mobile-layout": { total: 1, passed: 1, skipped: 0, failed: 0, flaky: 0 }
  });
  assert.equal(fs.statSync(output).mode & 0o777, 0o600);
  assert.equal(fs.readFileSync(output, "utf8").includes("private test"), false);
  assert.throws(() => new Reporter({}, {
    GITHUB_SHA: "a".repeat(40), GITHUB_RUN_ID: "123456", GITHUB_RUN_ATTEMPT: "2",
    RUNNER_TEMP: root, PLATFORM_WEB_HERMETIC_SMOKE_SHARD: "desktop-mobile",
    PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS: "desktop,desktop", PLATFORM_WEB_HERMETIC_SMOKE_SUMMARY: path.join(root, "bad.json")
  }), /project inventory is invalid/u);

  const loaderRoot = path.join(root, "playwright-loader");
  const testDirectory = path.join(loaderRoot, "tests");
  fs.mkdirSync(testDirectory, { recursive: true, mode: 0o700 });
  const playwrightTestPackage = path.resolve(__dirname, "../../node_modules/@playwright/test");
  const loaderOutput = path.join(root, "loader-summary.json");
  const configPath = path.join(loaderRoot, "playwright.config.cjs");
  fs.writeFileSync(path.join(testDirectory, "loader.spec.cjs"), [
    `const { test, expect } = require(${JSON.stringify(playwrightTestPackage)});`,
    'test("browserless reporter loader fixture", () => { expect(1 + 1).toBe(2); });',
    ""
  ].join("\n"), { mode: 0o600 });
  fs.writeFileSync(configPath, [
    'const path = require("node:path");',
    "module.exports = {",
    `  testDir: ${JSON.stringify(testDirectory)},`,
    `  outputDir: ${JSON.stringify(path.join(loaderRoot, "output"))},`,
    `  reporter: [[${JSON.stringify(path.resolve(__dirname, "web-hermetic-smoke-summary.cjs"))}, {}]],`,
    '  projects: [{ name: "desktop", use: { browserName: "chromium" } }],',
    "  workers: 1,",
    "};",
    ""
  ].join("\n"), { mode: 0o600 });
  const playwrightCli = path.resolve(__dirname, "../../node_modules/@playwright/test/cli.js");
  const loaded = spawnSync(process.execPath, [playwrightCli, "test", "--config", configPath], {
    cwd: path.resolve(__dirname, "../.."),
    encoding: "utf8",
    env: {
      ...process.env,
      GITHUB_SHA: "b".repeat(40),
      GITHUB_RUN_ID: "654321",
      GITHUB_RUN_ATTEMPT: "1",
      RUNNER_TEMP: root,
      PLATFORM_WEB_HERMETIC_SMOKE_SHARD: "desktop-mobile",
      PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS: "desktop,mobile-layout",
      PLATFORM_WEB_HERMETIC_SMOKE_SUMMARY: loaderOutput
    },
    timeout: 20_000,
    maxBuffer: 1024 * 1024
  });
  assert.equal(loaded.error, undefined, loaded.error?.message);
  assert.equal(loaded.status, 0, `${loaded.stdout}\n${loaded.stderr}`);
  const loadedSummary = JSON.parse(fs.readFileSync(loaderOutput, "utf8"));
  assert.equal(loadedSummary.status, "success", `${JSON.stringify(loadedSummary)}\n${loaded.stdout}\n${loaded.stderr}`);
  assert.equal(loadedSummary.expected_test_count, 1);
  assert.equal(loadedSummary.executed_test_count, 1);
  assert.equal(loadedSummary.projects.desktop.passed, 1);
  assert.deepEqual(loadedSummary.identity, {
    schema: 1,
    source_sha: "b".repeat(40),
    run_id: "654321",
    run_attempt: "1"
  });
  process.stdout.write("web-hermetic-smoke-summary-contract: PASS\n");
} finally {
  fs.rmSync(root, { recursive: true, force: true });
}
