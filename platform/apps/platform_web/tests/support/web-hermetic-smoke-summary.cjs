"use strict";

/* eslint @typescript-eslint/no-require-imports: "off" -- Playwright loads this reporter as CommonJS. */

const fs = require("node:fs");
const crypto = require("node:crypto");
const path = require("node:path");

const EXPECTED_PROJECTS = new Set(["desktop", "wide-1300", "tablet-820", "mobile-layout"]);

function identityFromEnvironment(environment) {
  const sourceSha = environment.GITHUB_SHA ?? "";
  const runId = environment.GITHUB_RUN_ID ?? "";
  const runAttempt = environment.GITHUB_RUN_ATTEMPT ?? "";
  if (!/^[0-9a-f]{40}$/.test(sourceSha) || !/^[1-9][0-9]{0,19}$/.test(runId) || !/^[1-9][0-9]{0,5}$/.test(runAttempt)) {
    throw new Error("smoke summary source identity is malformed");
  }
  return { schema: 1, source_sha: sourceSha, run_id: runId, run_attempt: runAttempt };
}

function expectedProjects(environment) {
  const shard = environment.PLATFORM_WEB_HERMETIC_SMOKE_SHARD ?? "";
  const projects = (environment.PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS ?? "").split(",").filter(Boolean);
  const expectedByShard = {
    "desktop-mobile": ["desktop", "mobile-layout"],
    "wide-tablet": ["wide-1300", "tablet-820"]
  };
  const fixed = expectedByShard[shard];
  if (!fixed || projects.length !== 2 || new Set(projects).size !== 2 || projects.some((project) => !EXPECTED_PROJECTS.has(project)) ||
      projects.slice().sort().join(",") !== fixed.slice().sort().join(",")) {
    throw new Error("smoke summary project inventory is invalid");
  }
  return { shard, projects };
}

class WebHermeticSmokeSummaryReporter {
  constructor(_options = {}, environment = process.env) {
    this.identity = identityFromEnvironment(environment);
    const expected = expectedProjects(environment);
    this.shard = expected.shard;
    this.projects = expected.projects;
    this.outputPath = environment.PLATFORM_WEB_HERMETIC_SMOKE_SUMMARY ?? "";
    const runnerTemp = environment.RUNNER_TEMP ?? "";
    if (!path.isAbsolute(this.outputPath) || !path.isAbsolute(runnerTemp) ||
        !(path.resolve(this.outputPath).startsWith(`${path.resolve(runnerTemp)}${path.sep}`))) {
      throw new Error("smoke summary output location is invalid");
    }
    this.counts = Object.fromEntries(this.projects.map((project) => [project, { total: 0, passed: 0, skipped: 0, failed: 0, flaky: 0 }]));
    this.expectedTestIds = [];
    this.executedTestIds = new Set();
  }

  onBegin(_config, suite) {
    this.expectedTestIds = suite.allTests().map((test) => test.id).sort();
    if (this.expectedTestIds.length === 0 || new Set(this.expectedTestIds).size !== this.expectedTestIds.length) {
      throw new Error("smoke summary expected test inventory is empty or duplicated");
    }
  }

  onTestEnd(test, result) {
    const project = test.parent?.project?.()?.name;
    const counts = this.counts[project];
    if (!counts) throw new Error("smoke summary observed an unexpected project");
    this.executedTestIds.add(test.id);
    counts.total += 1;
    if (result.status === "skipped") counts.skipped += 1;
    else if (result.status === test.expectedStatus) counts.passed += 1;
    else counts.failed += 1;
    if (result.retry > 0) counts.flaky += 1;
  }

  onEnd(result) {
    const executed = [...this.executedTestIds].sort();
    const complete = executed.length === this.expectedTestIds.length &&
      executed.every((testId, index) => testId === this.expectedTestIds[index]);
    const summary = {
      schema: 1,
      identity: this.identity,
      shard: this.shard,
      expected_projects: this.projects,
      status: result.status === "passed" && complete ? "success" : "failure",
      expected_test_count: this.expectedTestIds.length,
      executed_test_count: executed.length,
      test_id_digest: crypto.createHash("sha256").update(this.expectedTestIds.join("\n")).digest("hex"),
      projects: this.counts
    };
    const descriptor = fs.openSync(this.outputPath, "wx", 0o600);
    try {
      fs.writeFileSync(descriptor, `${JSON.stringify(summary)}\n`, { encoding: "utf8" });
    } finally {
      fs.closeSync(descriptor);
    }
  }
}

module.exports = WebHermeticSmokeSummaryReporter;
