/* eslint @typescript-eslint/no-require-imports: "off" -- Playwright loads this reporter as CommonJS. */
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");

const PUBLIC_REQUIRED = [
  "candidate:artifact-identity",
  "candidate:anonymous-public-routes",
  "candidate:public-content-rendering",
];
const PUBLIC_PROJECTS = ["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"];
const REQUIRED = [
  ...PUBLIC_PROJECTS.flatMap((project) => PUBLIC_REQUIRED.map((journey) => `${journey}@${project}`)),
  "candidate:user-workflow@desktop-chromium",
];

class CandidateQaReporter {
  constructor(options) {
    this.outputFile = options.outputFile;
    this.sourceSha = options.sourceSha;
    this.runId = options.runId;
    this.releaseSlug = options.releaseSlug;
    this.publicFixtureManifestSha256 = options.publicFixtureManifestSha256;
    this.publicSourceId = options.publicSourceId;
    this.tests = new Map();
  }

  onTestEnd(test, result) {
    const projectName = test.parent?.project?.()?.name ?? "unknown";
    const title = `${test.title}@${projectName}`;
    const outcome = result.status;
    this.tests.set(title, {
      outcome,
      expected: result.expectedStatus,
      retry: result.retry,
    });
  }

  async onEnd(result) {
    const outcomes = [...this.tests.entries()];
    const titleDigest = crypto.createHash("sha256")
      .update(JSON.stringify(outcomes.map(([id]) => id).sort()))
      .digest("hex");
    const counts = {
      total: outcomes.length,
      passed: outcomes.filter(([, value]) => value.outcome === "passed" && value.retry === 0).length,
      failed: outcomes.filter(([, value]) => ["failed", "timedOut", "interrupted"].includes(value.outcome)).length,
      skipped: outcomes.filter(([, value]) => value.outcome === "skipped").length,
      flaky: outcomes.filter(([, value]) => value.outcome === "passed" && value.retry > 0).length,
    };
    const complete = REQUIRED.length === this.tests.size
      && REQUIRED.every((id) => this.tests.has(id))
      && counts.total === REQUIRED.length
      && counts.passed === REQUIRED.length
      && counts.failed === 0
      && counts.skipped === 0
      && counts.flaky === 0
      && result?.status === "passed";
    const report = {
      schema_version: 1,
      status: complete ? "passed" : "failed",
      source_sha: this.sourceSha,
      release_slug: this.releaseSlug,
      run_id: this.runId,
      public_fixture_manifest_sha256: this.publicFixtureManifestSha256,
      public_source_id: this.publicSourceId,
      test_counts: counts,
      test_identity_sha256: titleDigest,
      journeys: REQUIRED,
      cleanup_receipt_sha256: null,
    };
    fs.mkdirSync(path.dirname(this.outputFile), { recursive: true, mode: 0o700 });
    const temporary = `${this.outputFile}.${process.pid}.tmp`;
    fs.writeFileSync(temporary, `${JSON.stringify(report)}\n`, { mode: 0o600, flag: "wx" });
    fs.renameSync(temporary, this.outputFile);
    try { fs.chmodSync(this.outputFile, 0o600); } catch { /* create mode is already private */ }
    process.stdout.write(`candidate-qa: ${report.status.toUpperCase()} total=${counts.total} passed=${counts.passed} failed=${counts.failed} skipped=${counts.skipped} flaky=${counts.flaky}\n`);
  }
}

module.exports = CandidateQaReporter;
