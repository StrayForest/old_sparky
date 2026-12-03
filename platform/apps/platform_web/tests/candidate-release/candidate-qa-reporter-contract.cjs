/* eslint @typescript-eslint/no-require-imports: "off" -- This contract runs as CommonJS. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const Reporter = require("./candidate-qa-reporter.cjs");

const publicRequired = [
  "candidate:artifact-identity",
  "candidate:anonymous-public-routes",
  "candidate:public-content-rendering",
];
const publicProjects = ["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"];
const required = [
  ...publicProjects.flatMap((project) => publicRequired.map((journey) => `${journey}@${project}`)),
  "candidate:user-workflow@desktop-chromium",
];
const saved = {
  mkdirSync: fs.mkdirSync,
  writeFileSync: fs.writeFileSync,
  renameSync: fs.renameSync,
  chmodSync: fs.chmodSync,
};

function captureReport(results, runStatus = "passed") {
  let reportBytes = null;
  fs.mkdirSync = () => undefined;
  fs.writeFileSync = (_file, bytes) => { reportBytes = String(bytes); };
  fs.renameSync = () => undefined;
  fs.chmodSync = () => undefined;
  try {
    const reporter = new Reporter({
      outputFile: "/private/report.json",
      sourceSha: "a".repeat(40),
      runId: "123456789-1",
      releaseSlug: "release-a123456789abc",
      publicFixtureManifestSha256: "b".repeat(64),
      publicSourceId: "https://old-sparky.com/api/v1/content/patch-index",
    });
    for (const result of results) {
      const [title, projectName] = result.title.split("@");
      reporter.onTestEnd({ title, parent: { project: () => ({ name: projectName }) } }, {
        status: result.status,
        expectedStatus: result.expectedStatus ?? "passed",
        retry: result.retry ?? 0,
      });
    }
    reporter.onEnd({ status: runStatus });
    assert.ok(reportBytes);
    return JSON.parse(reportBytes);
  } finally {
    fs.mkdirSync = saved.mkdirSync;
    fs.writeFileSync = saved.writeFileSync;
    fs.renameSync = saved.renameSync;
    fs.chmodSync = saved.chmodSync;
  }
}

const allPassed = required.map((title) => ({ title, status: "passed" }));
const pass = captureReport(allPassed);
assert.equal(pass.status, "passed");
assert.deepEqual(pass.test_counts, { total: 10, passed: 10, failed: 0, skipped: 0, flaky: 0 });
assert.deepEqual(pass.journeys, required);
assert.match(pass.test_identity_sha256, /^[a-f0-9]{64}$/u);

const missing = captureReport(allPassed.slice(1));
assert.equal(missing.status, "failed");
const failed = captureReport(allPassed.map((result, index) => index === 2 ? { ...result, status: "failed" } : result));
assert.equal(failed.status, "failed");
const skipped = captureReport(allPassed.map((result, index) => index === 1 ? { ...result, status: "skipped" } : result));
assert.equal(skipped.status, "failed");
assert.equal(skipped.test_counts.skipped, 1);
const flaky = captureReport(allPassed.map((result, index) => index === 0 ? { ...result, retry: 1 } : result));
assert.equal(flaky.status, "failed");
assert.equal(flaky.test_counts.flaky, 1);
const incompleteRun = captureReport(allPassed, "failed");
assert.equal(incompleteRun.status, "failed");

process.stdout.write("candidate-qa-reporter-contract: PASS\n");
