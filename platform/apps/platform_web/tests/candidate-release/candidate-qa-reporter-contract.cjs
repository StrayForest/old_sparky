/* eslint @typescript-eslint/no-require-imports: "off" -- This contract runs as CommonJS. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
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
const candidateSourceFile = path.resolve(__dirname, "candidate-acceptance.spec.ts");
const saved = {
  mkdirSync: fs.mkdirSync,
  writeFileSync: fs.writeFileSync,
  renameSync: fs.renameSync,
  chmodSync: fs.chmodSync,
  stdoutWrite: process.stdout.write,
};
let reporterOutput = "";

function captureReport(results, runStatus = "passed") {
  let reportBytes = null;
  reporterOutput = "";
  fs.mkdirSync = () => undefined;
  fs.writeFileSync = (_file, bytes) => { reportBytes = String(bytes); };
  fs.renameSync = () => undefined;
  fs.chmodSync = () => undefined;
  process.stdout.write = (chunk) => {
    reporterOutput += Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk);
    return true;
  };
  try {
    const reporter = new Reporter({
      outputFile: "/private/report.json",
      sourceSha: "a".repeat(40),
      runId: "123456789-1",
      releaseSlug: "release-a123456789abc",
      publicFixtureManifestSha256: "b".repeat(64),
      publicSourceId: "https://old-sparky.com/api/v1/content/patch-index",
      candidateSourceFile,
    });
    for (const result of results) {
      const [title, projectName] = result.title.split("@");
      const expectedStatus = result.expectedStatus ?? "passed";
      const expectedOutcome = result.caseOutcome ?? (result.status === expectedStatus ? "expected" : "unexpected");
      reporter.onTestEnd({
        title,
        expectedStatus,
        outcome: () => expectedOutcome,
        parent: { project: () => ({ name: projectName }) },
      }, {
        status: result.status,
        expectedStatus,
        retry: result.retry ?? 0,
        errors: result.errors ?? [],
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
    process.stdout.write = saved.stdoutWrite;
  }
}

const allPassed = required.map((title) => ({ title, status: "passed" }));
const pass = captureReport(allPassed);
assert.equal(pass.status, "passed");
assert.deepEqual(pass.test_counts, { total: 10, passed: 10, failed: 0, skipped: 0, flaky: 0 });
assert.deepEqual(pass.journeys, required);
assert.match(pass.test_identity_sha256, /^[a-f0-9]{64}$/u);
assert.match(reporterOutput, /candidate-qa: PASSED total=10 passed=10 failed=0 skipped=0 flaky=0 unexpected_test_ids=false/u);

const unexpectedPass = captureReport(allPassed.map((result, index) => index === 0
  ? { ...result, expectedStatus: "failed", caseOutcome: "unexpected" }
  : result));
assert.equal(unexpectedPass.status, "failed");
assert.deepEqual(unexpectedPass.test_counts, { total: 10, passed: 9, failed: 1, skipped: 0, flaky: 0 });
assert.match(reporterOutput, /journey=candidate:artifact-identity@desktop-chromium stage=test_execution family=other/u);

const missing = captureReport(allPassed.slice(1));
assert.equal(missing.status, "failed");
assert.match(reporterOutput, /journey=candidate:artifact-identity@desktop-chromium stage=test_discovery family=config/u);
assert.match(reporterOutput, /unexpected_test_ids=false/u);
const failed = captureReport(allPassed.map((result, index) => index === 2 ? { ...result, status: "failed" } : result));
assert.equal(failed.status, "failed");
const skipped = captureReport(allPassed.map((result, index) => index === 1 ? { ...result, status: "skipped" } : result));
assert.equal(skipped.status, "failed");
assert.equal(skipped.test_counts.skipped, 1);
const flaky = captureReport(allPassed.map((result, index) => index === 0
  ? { ...result, retry: 1, caseOutcome: "flaky" }
  : result));
assert.equal(flaky.status, "failed");
assert.equal(flaky.test_counts.flaky, 1);
const incompleteRun = captureReport(allPassed, "failed");
assert.equal(incompleteRun.status, "failed");

const failures = [
  { message: "browserType.launch: Executable doesn't exist at /private/browser/path", family: "browsermissing", stage: "browser_startup" },
  { message: "Host system is missing dependencies to run browsers: libprivate.so.1", family: "dependency", stage: "browser_startup" },
  { message: "browserType.launch: Failed to launch browser process", family: "launch", stage: "browser_startup" },
  { message: "page.goto: net::ERR_CERT_AUTHORITY_INVALID at https://candidate.local.test:8443/private?session=secret-token", family: "tls", stage: "page_navigation" },
  { message: "page.goto: net::ERR_NAME_NOT_RESOLVED at candidate.local.test", family: "dns", stage: "page_navigation" },
  { message: "page.goto: net::ERR_CONNECTION_REFUSED", family: "connection_refused", stage: "page_navigation" },
  { message: "page.goto: Timeout 15000ms exceeded", family: "timeout", stage: "page_navigation" },
  { message: "Error: expect(locator).toBeVisible() failed: <div>private content</div>", family: "assertion", stage: "assertion" },
  { message: "Playwright project configuration has an invalid baseURL", family: "config", stage: "configuration" },
  { message: "opaque failure with cookie=secret-cookie-value", family: "other", stage: "test_execution" },
];
const diagnosed = captureReport(allPassed.map((result, index) => ({
  ...result,
  status: "failed",
  errors: [{
    message: failures[index].message,
    stack: `Error\n at private path: ${failures[index].message}`,
    ...(index === 2 ? {
      cause: {
        message: "Chromium sandboxing failed! private-sandbox-marker",
        stack: "Error\n at /private/sandbox/source",
      },
    } : {}),
    ...(index === 3 ? {
      location: {
        file: path.resolve(__dirname, "other", "candidate-acceptance.spec.ts"),
        line: 123,
        column: 9,
      },
    } : {}),
    ...(index === 7 ? {
      location: { file: candidateSourceFile, line: 123, column: 9 },
    } : {}),
  }],
})));
assert.equal(diagnosed.status, "failed");
assert.deepEqual(diagnosed.test_counts, { total: 10, passed: 0, failed: 10, skipped: 0, flaky: 0 });
for (const [index, failure] of failures.entries()) {
  assert.ok(reporterOutput.includes(`journey=${required[index]} stage=${failure.stage} family=${failure.family}`));
}
assert.ok(reporterOutput.includes("launch_reason=sandbox_denied"));
assert.ok(reporterOutput.includes("launch_reason=executable_missing"));
assert.ok(reporterOutput.includes("launch_reason=host_dependencies_missing"));
assert.ok(reporterOutput.includes("source=candidate-acceptance.spec.ts:123:9"));
assert.equal((reporterOutput.match(/candidate-qa-failure:/gu) ?? []).length, 10);
assert.doesNotMatch(reporterOutput, /secret-token|secret-cookie-value|private content|https:\/\/|<div/u);
assert.doesNotMatch(reporterOutput, /private-sandbox-marker/u);
assert.doesNotMatch(reporterOutput, /\/private\//u);
assert.doesNotMatch(JSON.stringify(diagnosed), /secret-token|secret-cookie-value|private content|candidate\.local\.test|<div/u);
assert.doesNotMatch(JSON.stringify(diagnosed), /private-sandbox-marker/u);

const outOfRangeLocation = captureReport(allPassed.map((result, index) => index === 7 ? {
  ...result,
  status: "failed",
  errors: [{
    message: "Error: expect(locator).toBeVisible() failed: private content",
    location: { file: candidateSourceFile, line: 10001, column: 9 },
  }],
} : result));
assert.equal(outOfRangeLocation.status, "failed");
assert.doesNotMatch(reporterOutput, /source=|candidate-acceptance\.spec\.ts/u);
assert.doesNotMatch(reporterOutput, /\/private\/|private content/u);

let deepCause = { message: "No usable sandbox! private-deep-cause" };
for (let depth = 0; depth < 4; depth += 1) deepCause = { message: `bounded cause ${depth}`, cause: deepCause };
const boundedCause = captureReport(allPassed.map((result, index) => index === 0 ? {
  ...result,
  status: "failed",
  errors: [{ message: "browserType.launch failed", cause: deepCause }],
} : result));
assert.equal(boundedCause.status, "failed");
assert.ok(reporterOutput.includes("launch_reason=unclassified"));
assert.doesNotMatch(reporterOutput, /No usable sandbox|private-deep-cause|bounded cause/u);

const unexpectedTest = captureReport([
  ...allPassed.map((result) => ({ ...result, status: "failed" })),
  { title: "private-extra-title@private-project", status: "failed" },
]);
assert.equal(unexpectedTest.status, "failed");
assert.deepEqual(unexpectedTest.test_counts, { total: 11, passed: 0, failed: 11, skipped: 0, flaky: 0 });
assert.equal((reporterOutput.match(/candidate-qa-failure:/gu) ?? []).length, 10);
assert.match(reporterOutput, /unexpected_test_ids=true/u);
assert.doesNotMatch(reporterOutput, /private-extra-title|private-project/u);

process.stdout.write("candidate-qa-reporter-contract: PASS\n");
