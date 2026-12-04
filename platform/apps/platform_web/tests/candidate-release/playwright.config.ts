import { defineConfig, devices } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";

const origin = process.env.PLATFORM_CANDIDATE_ORIGIN ?? "";
const sourceSha = process.env.PLATFORM_CANDIDATE_SOURCE_SHA ?? "";
const archiveSha256 = process.env.PLATFORM_CANDIDATE_ARCHIVE_SHA256 ?? "";
const runId = process.env.PLATFORM_CANDIDATE_RUN_ID ?? "";
const candidateRoot = process.env.PLATFORM_CANDIDATE_ROOT ?? "";
const fixtureReceipt = process.env.PLATFORM_CANDIDATE_FIXTURE_RECEIPT ?? "";
const sessionFile = process.env.PLATFORM_CANDIDATE_SESSION_FILE ?? "";
const reportFile = process.env.PLATFORM_CANDIDATE_REPORT ?? "";
const publicFixtureDir = process.env.PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR ?? "";
const publicManifestFile = process.env.PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST ?? "";

if (!/^https:\/\/candidate\.local\.test:8443$/u.test(origin)) {
  throw new Error("Candidate QA requires the canonical private candidate origin.");
}
if (!/^[a-f0-9]{40}$/u.test(sourceSha) || !/^[a-f0-9]{64}$/u.test(archiveSha256) || !/^[0-9]+-[1-9][0-9]*$/u.test(runId)) {
  throw new Error("Candidate QA source or run identity is invalid.");
}
for (const [label, value] of Object.entries({
  PLATFORM_CANDIDATE_ROOT: candidateRoot,
  PLATFORM_CANDIDATE_FIXTURE_RECEIPT: fixtureReceipt,
  PLATFORM_CANDIDATE_SESSION_FILE: sessionFile,
  PLATFORM_CANDIDATE_REPORT: reportFile,
  PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR: publicFixtureDir,
  PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST: publicManifestFile,
})) {
  if (!path.isAbsolute(value)) throw new Error(`${label} must be an absolute private path.`);
}
const releaseJson = path.join(candidateRoot, "RELEASE.json");
const rootInfo = fs.lstatSync(candidateRoot);
const releaseInfo = fs.lstatSync(releaseJson);
if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink() || !releaseInfo.isFile() || releaseInfo.isSymbolicLink()) {
  throw new Error("Candidate QA requires the verified immutable candidate root.");
}
const releaseMetadata = JSON.parse(fs.readFileSync(releaseJson, "utf8")) as Record<string, unknown>;
if (
  typeof releaseMetadata.release_slug !== "string"
  || !/^[a-z0-9-]{1,100}$/u.test(releaseMetadata.release_slug)
  || releaseMetadata.source_git_commit !== sourceSha
) {
  throw new Error("Candidate release metadata has no canonical slug.");
}
for (const [label, value] of Object.entries({ fixtureReceipt, sessionFile, publicManifestFile })) {
  const info = fs.lstatSync(value);
  if (info.isSymbolicLink() || !info.isFile() || info.uid !== process.getuid?.() || (info.mode & 0o777) !== 0o600) {
    throw new Error(`${label} must be runner-owned mode 0600.`);
  }
}
if (fs.existsSync(reportFile) || fs.lstatSync(path.dirname(reportFile)).isSymbolicLink()) {
  throw new Error("Candidate report path must be fresh and private.");
}
const fixtureRootInfo = fs.lstatSync(publicFixtureDir);
if (fixtureRootInfo.isSymbolicLink() || !fixtureRootInfo.isDirectory() || fixtureRootInfo.uid !== process.getuid?.() || (fixtureRootInfo.mode & 0o777) !== 0o700) {
  throw new Error("Candidate public fixture directory identity is invalid.");
}
const publicManifestBytes = fs.readFileSync(publicManifestFile);
const publicManifest = JSON.parse(publicManifestBytes.toString("utf8")) as Record<string, unknown>;
if (
  path.resolve(path.dirname(publicManifestFile)) !== path.resolve(publicFixtureDir)
  ||
  publicManifest.schema_version !== 1
  || publicManifest.kind !== "platform-candidate-public-patch-fixture"
  || publicManifest.expected_source_sha !== sourceSha
  || publicManifest.run_id !== runId
  || publicManifest.source_id !== "https://old-sparky.com/api/v1/content/patch-index"
) {
  throw new Error("Candidate public content fixture identity is invalid.");
}

export default defineConfig({
  testDir: ".",
  testMatch: "candidate-acceptance.spec.ts",
  outputDir: path.join(path.dirname(reportFile), "candidate-playwright-results"),
  timeout: 600_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  reporter: [
    [path.join(__dirname, "candidate-qa-reporter.cjs"), {
      outputFile: reportFile,
      sourceSha,
      runId,
      releaseSlug: releaseMetadata.release_slug,
      publicFixtureManifestSha256: createHash("sha256").update(publicManifestBytes).digest("hex"),
      publicSourceId: publicManifest.source_id,
      candidateSourceFile: path.resolve(__dirname, "candidate-acceptance.spec.ts"),
    }],
  ],
  use: {
    baseURL: origin,
    ignoreHTTPSErrors: false,
    trace: "off",
    video: "off",
    screenshot: "off",
    launchOptions: { chromiumSandbox: true },
  },
  projects: [
    {
      name: "desktop-chromium",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 1000 } },
    },
    {
      name: "pixel-5-chromium",
      grepInvert: /candidate:user-workflow/u,
      use: { ...devices["Pixel 5"] },
    },
    {
      name: "iphone-13-webkit",
      grepInvert: /candidate:user-workflow/u,
      use: { ...devices["iPhone 13"], browserName: "webkit" },
    },
  ],
});
