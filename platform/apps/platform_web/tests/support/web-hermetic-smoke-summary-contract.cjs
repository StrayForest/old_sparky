"use strict";

/* eslint @typescript-eslint/no-require-imports: "off" -- Node contract tests run as CommonJS. */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const Reporter = require("./web-hermetic-smoke-summary.cjs");
const root = fs.mkdtempSync(path.join(os.tmpdir(), "web-smoke-summary-contract-"));
try {
  const output = path.join(root, "summary.json");
  const reporter = new Reporter({
    GITHUB_SHA: "a".repeat(40),
    GITHUB_RUN_ID: "123456",
    GITHUB_RUN_ATTEMPT: "2",
    RUNNER_TEMP: root,
    PLATFORM_WEB_HERMETIC_SMOKE_SHARD: "desktop-mobile",
    PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS: "desktop,mobile-layout",
    PLATFORM_WEB_HERMETIC_SMOKE_SUMMARY: output
  });
  const tests = [
    { id: "test-a", project: { name: "desktop" }, expectedStatus: "passed", title: "private test name" },
    { id: "test-b", project: { name: "desktop" }, expectedStatus: "skipped", title: "private skipped test" },
    { id: "test-c", project: { name: "mobile-layout" }, expectedStatus: "passed", title: "private test name" }
  ];
  reporter.onBegin({}, { allTests: () => tests });
  reporter.onTestEnd(tests[0], { status: "passed", retry: 0 });
  reporter.onTestEnd(tests[1], { status: "skipped", retry: 0 });
  reporter.onTestEnd(tests[2], { status: "passed", retry: 0 });
  reporter.onEnd({ status: "passed" });
  const summary = JSON.parse(fs.readFileSync(output, "utf8"));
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
  assert.throws(() => new Reporter({
    GITHUB_SHA: "a".repeat(40), GITHUB_RUN_ID: "123456", GITHUB_RUN_ATTEMPT: "2",
    RUNNER_TEMP: root, PLATFORM_WEB_HERMETIC_SMOKE_SHARD: "desktop-mobile",
    PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS: "desktop,desktop", PLATFORM_WEB_HERMETIC_SMOKE_SUMMARY: path.join(root, "bad.json")
  }), /project inventory is invalid/u);
  process.stdout.write("web-hermetic-smoke-summary-contract: PASS\n");
} finally {
  fs.rmSync(root, { recursive: true, force: true });
}
