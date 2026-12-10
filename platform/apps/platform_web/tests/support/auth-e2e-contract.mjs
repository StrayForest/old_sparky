import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const platformRoot = path.resolve(webRoot, "../..");
const repoRoot = path.resolve(platformRoot, "..");
const read = (relative) => readFileSync(path.join(repoRoot, relative), "utf8");

const apiLauncher = read("platform/apps/platform_web/tests/support/auth-e2e-api-launcher.cjs");
const nextLauncher = read("platform/apps/platform_web/tests/support/auth-e2e-next-launcher.cjs");
const config = read("platform/apps/platform_web/playwright.auth-lifecycle-e2e.config.ts");
const genericConfig = read("platform/apps/platform_web/playwright.config.ts");
const participantConfig = read("platform/apps/platform_web/playwright.participant.config.ts");
const ssrConfig = read("platform/apps/platform_web/playwright.ssr-diagnostic.config.ts");
const liveConfig = read("platform/apps/platform_web/playwright.live.config.ts");
const reporter = read("platform/apps/platform_web/tests/support/auth-e2e-safe-reporter.cjs");
const spec = read("platform/apps/platform_web/tests/smoke/auth-lifecycle-e2e.spec.ts");
const server = read("platform/tests/support/auth_lifecycle_e2e_server.py");
const hermetic = read("platform/tools/platform_web_hermetic.sh");
const childEnvSource = read("platform/apps/platform_web/tests/support/auth-e2e-child-env.cjs");
const diagnosticsSource = read("platform/apps/platform_web/tests/support/auth-e2e-python-diagnostics.cjs");

const serverFixtureEmail = server.match(/^FIXTURE_EMAIL = "([^"]+)"$/mu)?.[1];
const browserFixtureEmail = spec.match(/^const FIXTURE_EMAIL = "([^"]+)";$/mu)?.[1];
assert.equal(serverFixtureEmail, "auth-e2e@example.com");
assert.equal(browserFixtureEmail, serverFixtureEmail);

const require = createRequire(import.meta.url);
const { apiChildEnv, nextChildEnv } = require("./auth-e2e-child-env.cjs");
const AuthE2ESafeReporter = require("./auth-e2e-safe-reporter.cjs");
const {
  createPythonDiagnosticParser,
  shouldInitiateChildStop,
  shouldReportEarlyExit
} =
  require("./auth-e2e-python-diagnostics.cjs");
const parentOnly = {
  PATH: process.env.PATH || "/usr/bin:/bin",
  CI: "true",
  GITHUB_ACTIONS: "true",
  AUTH_E2E_PARENT_ONLY_SENTINEL: "parent-secret-sentinel",
  GITHUB_TOKEN: "parent-token-sentinel",
  PLATFORM_AUTH_E2E: "1",
  PLATFORM_AUTH_E2E_CONTROL_FILE: "/tmp/private/control",
  PLATFORM_ENV_FILE: "/dev/null",
  PLATFORM_ENVIRONMENT: "test",
  PLATFORM_DATABASE_URL: "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test",
  PLATFORM_DB_SCHEMA: "platform",
  PLATFORM_SECRET_KEY: "ci-only-auth-e2e-secret-key-with-more-than-32-chars",
  PLATFORM_REDIS_URL: "redis://127.0.0.1:6379/15",
  PLATFORM_CELERY_BROKER_URL: "redis://127.0.0.1:6379/13",
  PLATFORM_CELERY_RESULT_BACKEND: "redis://127.0.0.1:6379/14",
  PLATFORM_WEB_ORIGIN: "http://127.0.0.1:3100",
  PLATFORM_API_HOST: "127.0.0.1",
  PLATFORM_API_PORT: "3199",
  PLATFORM_PUBLIC_REGISTRATION_ENABLED: "true",
  PLATFORM_EMAIL_VERIFICATION_REQUIRED: "true",
  PLATFORM_TURNSTILE_MODE: "always",
  PLATFORM_TURNSTILE_SITE_KEY: "auth-e2e-public-site-key",
  PLATFORM_TURNSTILE_SECRET_KEY: "auth-e2e-not-a-provider-secret",
  PLATFORM_TURNSTILE_EXPECTED_HOSTNAME: "127.0.0.1",
  PLATFORM_AUTH_GENERIC_RESPONSE_MIN_SECONDS: "0",
  PLATFORM_UPLOAD_DIR: "/tmp/auth-e2e-uploads",
  PLATFORM_MEDIA_STAGING_DIR: "/tmp/auth-e2e-media",
  PLATFORM_RESEND_API_KEY: "must-not-forward",
  PLATFORM_SUPPORT_SMTP_PASSWORD: "must-not-forward",
  PLATFORM_GOOGLE_CLIENT_SECRET: "must-not-forward"
};
const forbiddenChildNames = [
  "AUTH_E2E_PARENT_ONLY_SENTINEL",
  "GITHUB_TOKEN",
  "PLATFORM_RESEND_API_KEY",
  "PLATFORM_SUPPORT_SMTP_PASSWORD",
  "PLATFORM_GOOGLE_CLIENT_SECRET"
];
const probeSource = `const forbidden = ${JSON.stringify(forbiddenChildNames)}; process.exit(forbidden.some((name) => process.env[name] !== undefined) ? 1 : 0);`;
for (const childEnv of [apiChildEnv(parentOnly), nextChildEnv(parentOnly)]) {
  const probe = spawnSync(process.execPath, ["-e", probeSource], {
    env: childEnv,
    encoding: "utf8"
  });
  assert.equal(probe.status, 0);
  assert.equal(probe.stdout, "");
  assert.equal(probe.stderr, "");
}
const nextEnv = nextChildEnv(parentOnly);
for (const name of [
  "PLATFORM_DATABASE_URL",
  "PLATFORM_REDIS_URL",
  "PLATFORM_AUTH_E2E_CONTROL_FILE",
  "PLATFORM_TURNSTILE_SECRET_KEY"
]) {
  assert.equal(nextEnv[name], undefined);
}
assert.equal(childEnvSource.includes("const API_NAMES = ["), true);

assert.match(apiLauncher, /apiChildEnv\(\)/u);
assert.match(nextLauncher, /nextChildEnv\(\)/u);
assert.match(apiLauncher, /env,\s*stdio:\s*\["ignore",\s*"ignore",\s*"pipe"\]/u);
assert.match(apiLauncher, /createPythonDiagnosticParser\(platformRoot\)/u);
assert.match(diagnosticsSource, /SAFE_STAGES\.has\(progress\[1\]\)/u);
assert.match(diagnosticsSource, /SAFE_CATEGORIES\.has\(startup\[2\]\)/u);
assert.match(server, /AUTH_E2E_API_STARTUP status=failed stage=\{STARTUP_STAGE\}/u);
assert.match(server, /f"category=\{category\}"/u);
assert.match(server, /endpoint\.__annotations__\["request"\]\s*=\s*Request/u);
assert.match(server, /endpoint\.__annotations__\["return"\]\s*=\s*JSONResponse/u);
assert.match(server, /_startup_stage\("route-registration"\)/u);
const apiServeSource = server.slice(server.indexOf("async def serve()"), server.indexOf("def main()"));
assert.equal((apiServeSource.match(/validate_environment\(\)/gu) ?? []).length, 1);
assert.ok(apiServeSource.indexOf("validate_environment()") < apiServeSource.indexOf("LocalSmtpCapture()"));
assert.match(apiServeSource, /os\.environ\["PLATFORM_EMAIL_SENDER_EMAIL"\]\s*=\s*"Auth E2E/u);
assert.match(apiServeSource, /_require\(settings\.platform_support_smtp_host == "127\.0\.0\.1"/u);
assert.match(server, /if str\(PLATFORM_ROOT\) not in sys\.path:/u);
assert.match(server, /AUTH_E2E_API_PROGRESS stage=\{stage\}/u);
assert.match(apiLauncher, /createPythonDiagnosticParser\(platformRoot\)/u);
assert.match(apiLauncher, /shouldReportEarlyExit\(\{ stopping, spawnFailed \}\)/u);
assert.match(apiLauncher, /shouldInitiateChildStop\(/u);
assert.match(apiLauncher, /child\.on\("exit"/u);
assert.match(apiLauncher, /child\.on\("close"/u);
assert.match(diagnosticsSource, /AUTH_E2E_API_EXIT status=" \+ safeStatus \+ " stage=/u);
assert.match(server, /AUTH_E2E_UVICORN_FAILURE category=/u);
assert.match(server, /uvicorn_logger\.isEnabledFor = lambda level: level >= logging\.ERROR/u);
assert.match(apiLauncher, /status = stopping \? "parent-stop" : "early"/u);
assert.doesNotMatch(diagnosticsSource, /process\.stderr\.write\(chunk|console\.(?:log|error)\(line/u);
assert.match(apiLauncher, /apiChildEnv\(\)/u);
assert.doesNotMatch(apiLauncher, /env\s*:\s*\{\s*\.\.\.process\.env/u);
assert.match(nextLauncher, /nextChildEnv\(\)/u);
assert.match(nextLauncher, /env,\s*stdio:\s*"ignore"/u);
assert.doesNotMatch(nextLauncher, /\.\.\.process\.env/u);

assert.match(config, /testMatch:\s*"\*\*\/auth-lifecycle-e2e\.spec\.ts"/u);
assert.doesNotMatch(config, /^\s*projects\s*:/mu);
assert.match(config, /retries:\s*0/u);
assert.match(config, /trace:\s*"off"/u);
assert.match(config, /video:\s*"off"/u);
assert.match(config, /screenshot:\s*"off"/u);
assert.match(config, /auth-e2e-safe-reporter\.cjs/u);
assert.match(config, /auth-e2e-api-launcher\.cjs/u);
assert.match(config, /auth-e2e-next-launcher\.cjs/u);
assert.match(config, /name: "auth-e2e-api"/u);
assert.match(config, /name: "auth-e2e-next"/u);
assert.match(genericConfig, /sharedIgnoredSpecs\s*=\s*\[[\s\S]*?"auth-lifecycle-e2e\.spec\.ts"/u);
assert.match(genericConfig, /testIgnore:\s*sharedIgnoredSpecs/u);
for (const source of [config, genericConfig, participantConfig, ssrConfig]) {
  assert.ok(source.includes("mkdir -p .next && rm -rf .next/standalone && cp -a"));
}

const preparedSequence = genericConfig.match(
  /const standaloneWebServerCommand = \[\s*preparedBuildDir\s*\?\s*`([^`]*)`\s*:\s*"([^"]*)",\s*"([^"]*)",\s*"([^"]*)",\s*preparedBuildDir\s*\?\s*`([^`]*)`/u,
);
assert.ok(preparedSequence, "general smoke must retain the prepared standalone copy sequence");
const fixtureRoot = mkdtempSync(path.join(tmpdir(), "web-prepared-copy-contract-"));
try {
  const preparedBuild = path.join(fixtureRoot, "prepared-build");
  const workspace = path.join(fixtureRoot, "fresh-workspace");
  mkdirSync(path.join(preparedBuild, "standalone"), { recursive: true });
  mkdirSync(path.join(preparedBuild, "static", "chunks"), { recursive: true });
  mkdirSync(path.join(preparedBuild, "public"), { recursive: true });
  mkdirSync(workspace, { recursive: true });
  writeFileSync(path.join(preparedBuild, "standalone", "server.js"), "// fixture\n");
  writeFileSync(path.join(preparedBuild, "static", "chunks", "fixture.js"), "fixture\n");
  writeFileSync(path.join(preparedBuild, "public", "fixture.txt"), "fixture\n");
  assert.equal(existsSync(path.join(workspace, ".next")), false);
  const copyCommand = [preparedSequence[1], preparedSequence[3], preparedSequence[4], preparedSequence[5]]
    .map((part) => part.replaceAll("${preparedBuildDir}", preparedBuild))
    .join(" && ");
  const preparedCopy = spawnSync("/bin/bash", ["-euc", copyCommand], {
    cwd: workspace,
    encoding: "utf8",
    timeout: 10_000,
  });
  assert.equal(preparedCopy.error, undefined, preparedCopy.error?.message);
  assert.equal(preparedCopy.status, 0, `${preparedCopy.stdout}\n${preparedCopy.stderr}`);
  assert.equal(readFileSync(path.join(workspace, ".next/standalone/server.js"), "utf8"), "// fixture\n");
  assert.equal(readFileSync(path.join(workspace, ".next/standalone/.next/static/chunks/fixture.js"), "utf8"), "fixture\n");
  assert.equal(readFileSync(path.join(workspace, ".next/standalone/public/fixture.txt"), "utf8"), "fixture\n");
} finally {
  rmSync(fixtureRoot, { recursive: true, force: true });
}
assert.match(liveConfig, /testIgnore:\s*\["auth-lifecycle-e2e\.spec\.ts"\]/u);
assert.match(reporter, /const EXPECTED_TESTS = new Set\(\[/u);
assert.match(reporter, /const EXPECTED_PROJECT_NAME = ""/u);
assert.match(reporter, /function isExpectedTest\(test\)/u);
assert.match(reporter, /onError\(error\)/u);
assert.match(reporter, /process\.argv\.includes\("--list"\)/u);
assert.match(reporter, /this\.discoveryRequested === this\.listMode/u);
assert.match(reporter, /AUTH_E2E_SETUP_ERROR category=\$\{category\} component=\$\{component\} source=\$\{source\} line=\$\{line\}/u);
assert.match(reporter, /AUTH_E2E_API_LAUNCH status=/u);
assert.match(reporter, /AUTH_E2E_NEXT_LAUNCH status=/u);
assert.match(reporter, /AUTH_E2E_DISCOVERY status=\$\{status\} tests=/u);
assert.match(reporter, /return \{ status: "failed" \}/u);
assert.match(reporter, /AUTH_E2E status=\$\{status\} tests=/u);
assert.match(reporter, /AUTH_E2E_FAILURE test=auth-lifecycle stage=\$\{stage\} category=\$\{category\} source=\$\{source\}/u);
assert.match(reporter, /const EXPECTED_STEPS = new Set\(\[/u);
assert.match(reporter, /const SAFE_SUBSTEPS = new Map\(\[/u);
assert.match(reporter, /const LOGIN_FAILURE_MARKER = \/\^AUTH_E2E_LOGIN_FAILURE/u);
assert.match(reporter, /const LOGOUT_DIAGNOSTIC_MARKER = \/\^AUTH_E2E_LOGOUT_DIAGNOSTIC/u);
assert.match(reporter, /onStdOut\(chunk, test\)/u);
assert.ok(spec.includes("AUTH_E2E_SUBSTEP event=start stage=${stage} step=${substep} outcome=started elapsed_ms=0"));
assert.ok(spec.includes("AUTH_E2E_SUBSTEP event=end stage=${stage} step=${substep} outcome=${outcome} elapsed_ms=${elapsedMs}"));
assert.match(spec, /url\.origin === API_ORIGIN && url\.pathname === "\/api\/v1\/auth\/login"/u);
assert.match(spec, /page\.off\("response", onResponse\)/u);
assert.match(spec, /throw error;\s*\}\s*\}\s*finally \{/u);
assert.match(spec, /AUTH_E2E_LOGIN_FAILURE stage=\$\{stage\} login_status=\$\{loginStatus\} path=\$\{path\}/u);
assert.match(spec, /event: "start" \| "end"/u);
assert.match(spec, /"profile-navigation"[\s\S]*"logout-click"[\s\S]*"logout-session-check"/u);
assert.match(spec, /request\.method\(\) === "POST"[\s\S]*url\.pathname === "\/api\/v1\/auth\/logout"/u);
assert.match(spec, /present=\$\{state\.present\}[\s\S]*visible=\$\{state\.visible\}[\s\S]*enabled=\$\{state\.enabled\}[\s\S]*status=\$\{safeStatus\}/u);
assert.match(spec, /"session-invalidation"/u);
assert.match(spec, /"extra-context-close"/u);
assert.ok(spec.includes("    throw error;\n  }\n}"));
assert.match(reporter, /function failedStage\(steps\)/u);
assert.doesNotMatch(reporter, /process\.stdout\.write\([^\n]*error\.message/u);
assert.match(reporter, /function safeFailureLine\(result\)/u);
assert.doesNotMatch(reporter, /error\.stack|attachments/u);
assert.doesNotMatch(reporter, /process\.stdout\.write\([^\n]*error\.message/u);

const authTitle = "auth lifecycle uses the real API, local mail capture, and strict verification";
const authSpecPath = path.join(webRoot, "tests/smoke/auth-lifecycle-e2e.spec.ts");
const expectedCase = (title = authTitle) => ({
  parent: { project: () => ({ name: "" }) },
  titlePath: () => ["", "", "tests/smoke/auth-lifecycle-e2e.spec.ts", title],
  location: { file: authSpecPath, line: 177 }
});
function exerciseReporter({
  discoveryFlag,
  listMode,
  cases = [expectedCase()],
  attempts = [],
  serverOutput,
  authSubstepOutput,
  authSubstepTest = expectedCase(),
  globalError = false,
  globalErrorMessage = "Timed out waiting for config.webServer."
}) {
  const originalArgv = process.argv;
  const originalCwd = process.cwd();
  const originalFlag = process.env.PLATFORM_AUTH_E2E_DISCOVERY_ONLY;
  const originalWrite = process.stdout.write;
  let output = "";
  try {
    process.chdir(webRoot);
    if (discoveryFlag === undefined) delete process.env.PLATFORM_AUTH_E2E_DISCOVERY_ONLY;
    else process.env.PLATFORM_AUTH_E2E_DISCOVERY_ONLY = discoveryFlag;
    process.argv = listMode
      ? [...originalArgv.filter((arg) => arg !== "--list"), "--list"]
      : originalArgv.filter((arg) => arg !== "--list");
    const reporterInstance = new AuthE2ESafeReporter();
    process.stdout.write = (chunk) => {
      output += String(chunk);
      return true;
    };
    try {
      reporterInstance.onBegin({}, { allTests: () => cases });
    } catch {
      // Playwright's reporter multiplexer catches reporter callback exceptions.
    }
    for (const attempt of attempts) {
      reporterInstance.onTestBegin(attempt.test);
      reporterInstance.onTestEnd(attempt.test, {
        status: attempt.status,
        retry: attempt.retry,
        steps: attempt.steps ?? [],
        errors: attempt.errors ?? []
      });
    }
    if (authSubstepOutput) {
      const chunks = Array.isArray(authSubstepOutput) ? authSubstepOutput : [authSubstepOutput];
      const stdoutTest = authSubstepTest ?? undefined;
      for (const chunk of chunks) reporterInstance.onStdOut(chunk, stdoutTest);
    }
    if (serverOutput) {
      const chunks = Array.isArray(serverOutput) ? serverOutput : [serverOutput];
      for (const chunk of chunks) reporterInstance.onStdErr(chunk);
    }
    if (globalError) {
      reporterInstance.onError({
        message: globalErrorMessage,
        location: { file: "/outside/source.ts", line: 9 }
      });
    }
    const end = reporterInstance.onEnd({ status: "passed" });
    return { end, output };
  } finally {
    process.stdout.write = originalWrite;
    process.argv = originalArgv;
    process.chdir(originalCwd);
    if (originalFlag === undefined) delete process.env.PLATFORM_AUTH_E2E_DISCOVERY_ONLY;
    else process.env.PLATFORM_AUTH_E2E_DISCOVERY_ONLY = originalFlag;
  }
}

const expectedAttempt = { test: expectedCase(), status: "passed", retry: 0 };
const actualProducerMarkers = [
  "AUTH_E2E_SUBSTEP event=start stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=started elapsed_ms=0\n",
  "AUTH_E2E_SUBSTEP event=end stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=passed elapsed_ms=42\n"
];
const authSubstepPass = exerciseReporter({ attempts: [expectedAttempt], authSubstepOutput: actualProducerMarkers });
assert.equal(authSubstepPass.end, undefined);
assert.match(authSubstepPass.output, /AUTH_E2E_SUBSTEP event=start stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=started elapsed_ms=0/u);
assert.match(authSubstepPass.output, /AUTH_E2E_SUBSTEP event=end stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=passed elapsed_ms=42/u);
const resetResponseDiagnosticSteps = [
  "reset-request-wrong-action-deliver",
  "reset-request-wrong-action-submit",
  "reset-request-wrong-action-counter",
  "reset-request-wrong-action-alert",
  "reset-request-missing-action-deliver",
  "reset-request-missing-action-submit",
  "reset-request-missing-action-counter",
  "reset-request-rejected-deliver",
  "reset-request-rejected-submit",
  "reset-request-rejected-counter"
];
for (const step of resetResponseDiagnosticSteps) {
  assert.ok(spec.includes(`"${step}"`), `auth lifecycle source omits the closed ${step} diagnostic`);
  assert.ok(reporter.includes(`"${step}"`), `auth lifecycle reporter omits the closed ${step} diagnostic`);
  const marker = `AUTH_E2E_SUBSTEP event=start stage=03-password-reset-and-session-invalidation step=${step} outcome=started elapsed_ms=0\n`;
  const projected = exerciseReporter({ attempts: [expectedAttempt], authSubstepOutput: [marker] });
  assert.match(projected.output, new RegExp(`AUTH_E2E_SUBSTEP event=start stage=03-password-reset-and-session-invalidation step=${step} outcome=started elapsed_ms=0`, "u"));
}
assert.doesNotMatch(reporter, /reset-request-response-code/u);
const logoutDiagnosticMarker = "AUTH_E2E_LOGOUT_DIAGNOSTIC stage=02-login-and-second-session present=yes visible=yes enabled=yes status=204\n";
const logoutDiagnosticPass = exerciseReporter({ attempts: [expectedAttempt], authSubstepOutput: [logoutDiagnosticMarker] });
assert.match(logoutDiagnosticPass.output, /AUTH_E2E_LOGOUT_DIAGNOSTIC stage=02-login-and-second-session present=yes visible=yes enabled=yes status=204/u);
const unsafeLogoutDiagnostic = exerciseReporter({
  attempts: [expectedAttempt],
  authSubstepOutput: [logoutDiagnosticMarker.trimEnd() + " url=http:\/\/127.0.0.1:3199\/logout?token=do-not-project\n"]
});
assert.doesNotMatch(unsafeLogoutDiagnostic.output, /AUTH_E2E_LOGOUT_DIAGNOSTIC/u);
const splitMarker = "AUTH_E2E_SUBSTEP event=start stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=started elapsed_ms=0\n";
const splitMarkerPass = exerciseReporter({
  attempts: [expectedAttempt],
  authSubstepOutput: [splitMarker.slice(0, 37), splitMarker.slice(37)]
});
assert.match(splitMarkerPass.output, /AUTH_E2E_SUBSTEP event=start stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=started elapsed_ms=0/u);
const oversizedSplitMarker = exerciseReporter({
  attempts: [expectedAttempt],
  authSubstepOutput: [
    "AUTH_E2E_SUBSTEP " + "x".repeat(300),
    "event=start stage=03-password-reset-and-session-invalidation step=session-invalidation outcome=started elapsed_ms=0\n"
  ]
});
assert.doesNotMatch(oversizedSplitMarker.output, /AUTH_E2E_SUBSTEP/u);
const authSubstepFailure = exerciseReporter({
  attempts: [{
    test: expectedCase(),
    status: "timedOut",
    retry: 0,
    steps: [{ title: "03-password-reset-and-session-invalidation", error: { name: "TimeoutError" } }],
    errors: [{
      message: "password=do-not-project",
      location: { file: authSpecPath, line: 300, column: 7 }
    }]
  }],
  authSubstepOutput: actualProducerMarkers[0]
});
assert.deepEqual(authSubstepFailure.end, { status: "failed" });
assert.match(authSubstepFailure.output, /AUTH_E2E_FAILURE test=auth-lifecycle stage=03-password-reset-and-session-invalidation category=timeout/u);
assert.match(authSubstepFailure.output, /AUTH_E2E status=failed/u);
assert.doesNotMatch(authSubstepFailure.output, /do-not-project|password=/u);
const afterAllCleanupMarker = "AUTH_E2E_SUBSTEP event=end stage=cleanup step=after-all-fixture-cleanup outcome=failed elapsed_ms=42\n";
const unassociatedCleanup = exerciseReporter({
  attempts: [expectedAttempt],
  authSubstepOutput: afterAllCleanupMarker,
  authSubstepTest: null
});
assert.match(unassociatedCleanup.output, /step=after-all-fixture-cleanup outcome=failed elapsed_ms=42/u);
const unassociatedOtherStage = exerciseReporter({
  attempts: [expectedAttempt],
  authSubstepOutput: actualProducerMarkers[0],
  authSubstepTest: null
});
assert.doesNotMatch(unassociatedOtherStage.output, /AUTH_E2E_SUBSTEP/u);
const loginFailureMarker = "AUTH_E2E_LOGIN_FAILURE stage=04-change-password-and-relogin login_status=401 path=login";
const safeLoginFailure = exerciseReporter({
  attempts: [expectedAttempt],
  authSubstepOutput: `${loginFailureMarker}\n`
});
assert.match(safeLoginFailure.output, /AUTH_E2E_LOGIN_FAILURE stage=04-change-password-and-relogin login_status=401 path=login/u);
for (const invalidLoginMarker of [
  "AUTH_E2E_LOGIN_FAILURE stage=unlisted login_status=401 path=login",
  "AUTH_E2E_LOGIN_FAILURE stage=04-change-password-and-relogin login_status=600 path=login",
  "AUTH_E2E_LOGIN_FAILURE stage=04-change-password-and-relogin login_status=401 path=https://secret.invalid/profile?token=secret-sentinel",
  "AUTH_E2E_LOGIN_FAILURE stage=04-change-password-and-relogin login_status=401 path=login url=https://secret.invalid password=secret-sentinel",
  "AUTH_E2E_LOGIN_FAILURE stage=04-change-password-and-relogin login_status=401 path=login body=secret-sentinel"
]) {
  const invalid = exerciseReporter({
    attempts: [expectedAttempt],
    authSubstepOutput: `${invalidLoginMarker}\n`
  });
  assert.doesNotMatch(invalid.output, /AUTH_E2E_LOGIN_FAILURE/u);
  assert.doesNotMatch(invalid.output, /secret-sentinel|password=|body=|https:\/\//u);
}
const otherProjectCase = {
  ...expectedCase(),
  parent: { project: () => ({ name: "webkit" }) },
  titlePath: () => ["", "webkit", "tests/smoke/auth-lifecycle-e2e.spec.ts", authTitle]
};
const otherProjectLogin = exerciseReporter({
  cases: [otherProjectCase],
  authSubstepOutput: `${loginFailureMarker}\n`,
  authSubstepTest: otherProjectCase
});
assert.doesNotMatch(otherProjectLogin.output, /AUTH_E2E_LOGIN_FAILURE/u);
for (const invalidMarker of [
  "AUTH_E2E_SUBSTEP event=start stage=unlisted-stage step=session-invalidation outcome=started elapsed_ms=0",
  "AUTH_E2E_SUBSTEP event=end stage=cleanup step=unknown-close outcome=failed elapsed_ms=1",
  "AUTH_E2E_SUBSTEP event=end stage=cleanup step=fixture-cleanup outcome=failed elapsed_ms=-1",
  "AUTH_E2E_SUBSTEP event=end stage=cleanup step=fixture-cleanup outcome=failed elapsed_ms=600001",
  "AUTH_E2E_SUBSTEP event=end stage=cleanup step=fixture-cleanup outcome=secret elapsed_ms=2",
  "AUTH_E2E_SUBSTEP event=start stage=cleanup step=fixture-cleanup outcome=started elapsed_ms=1",
  "AUTH_E2E_SUBSTEP event=end stage=cleanup step=fixture-cleanup outcome=failed elapsed_ms=2 password=secret-sentinel"
]) {
  const invalid = exerciseReporter({ attempts: [expectedAttempt], authSubstepOutput: invalidMarker });
  assert.doesNotMatch(invalid.output, /AUTH_E2E_SUBSTEP/u);
  assert.doesNotMatch(invalid.output, /secret-sentinel|password=/u);
}
assert.match(reporter, /elapsed <= 600_000/u);
assert.match(reporter, /discardSubstepStdoutLine/u);
const normalReporterPass = exerciseReporter({ attempts: [expectedAttempt] });
assert.equal(normalReporterPass.end, undefined);
assert.match(normalReporterPass.output, /AUTH_E2E status=passed tests=1 passed=1 failed=0/u);
const listReporterPass = exerciseReporter({ discoveryFlag: "1", listMode: true });
assert.equal(listReporterPass.end, undefined);
assert.match(listReporterPass.output, /AUTH_E2E_DISCOVERY status=passed tests=1 exact=1/u);
assert.doesNotMatch(listReporterPass.output, /AUTH_E2E status=passed/u);

for (const mismatch of [
  { discoveryFlag: undefined, listMode: true },
  { discoveryFlag: "1", listMode: false }
]) {
  const outcome = exerciseReporter({ ...mismatch, attempts: [expectedAttempt] });
  assert.deepEqual(outcome.end, { status: "failed" });
  assert.match(outcome.output, /AUTH_E2E status=failed/u);
  assert.doesNotMatch(outcome.output, /AUTH_E2E_DISCOVERY status=passed/u);
}

const wrongIdentity = exerciseReporter({ cases: [expectedCase("unexpected title")] });
assert.deepEqual(wrongIdentity.end, { status: "failed" });
assert.match(wrongIdentity.output, /status=invalid-suite tests=1 exact=0/u);
assert.match(wrongIdentity.output, /AUTH_E2E status=failed/u);
const emptySuite = exerciseReporter({ cases: [] });
assert.deepEqual(emptySuite.end, { status: "failed" });
assert.match(emptySuite.output, /status=invalid-suite tests=0 exact=0/u);
const skippedAttempt = exerciseReporter({
  attempts: [{ test: expectedCase(), status: "skipped", retry: 0 }]
});
assert.deepEqual(skippedAttempt.end, { status: "failed" });
assert.match(skippedAttempt.output, /AUTH_E2E status=failed tests=1 .*failed=1/u);
const secretAssertionFailure = exerciseReporter({
  attempts: [{
    test: expectedCase(),
    status: "failed",
    retry: 0,
    steps: [{ title: "01-registration-verification-code", error: { name: "Error" } }],
    errors: [{
      message: "password=secret-value token=secret-token",
      location: { file: authSpecPath, line: 198, column: 7 }
    }]
  }]
});
assert.deepEqual(secretAssertionFailure.end, { status: "failed" });
assert.match(
  secretAssertionFailure.output,
  /AUTH_E2E_FAILURE test=auth-lifecycle stage=01-registration-verification-code category=assertion source=tests\/smoke\/auth-lifecycle-e2e\.spec\.ts#01-registration-verification-code line=198/u
);
assert.doesNotMatch(secretAssertionFailure.output, /secret-value|secret-token|password=|token=/u);
const retriedAttempt = exerciseReporter({
  attempts: [{ test: expectedCase(), status: "passed", retry: 1 }]
});
assert.deepEqual(retriedAttempt.end, { status: "failed" });
assert.match(retriedAttempt.output, /AUTH_E2E status=failed/u);
const setupError = exerciseReporter({ attempts: [expectedAttempt], globalError: true });
assert.deepEqual(setupError.end, { status: "failed" });
assert.match(setupError.output, /AUTH_E2E_SETUP_ERROR category=webserver-setup component=unknown source=unknown line=0/u);
assert.match(setupError.output, /AUTH_E2E status=failed/u);
const namedServerError = exerciseReporter({
  attempts: [expectedAttempt],
  serverOutput: "\u001b[2m[auth-e2e-next] \u001b[0mlauncher could not start\n",
  globalError: true
});
assert.deepEqual(namedServerError.end, { status: "failed" });
assert.match(namedServerError.output, /AUTH_E2E_SETUP_ERROR category=webserver-setup component=next source=unknown line=0/u);
const apiStartupError = exerciseReporter({
  serverOutput: [
    "\u001b[2m[auth-e2e-api] \u001b[0mAUTH_E2E_API_PROGRESS stage=application-",
    "import\n[auth-e2e-api] AUTH_E2E_API_STARTUP status=failed stage=route-registration category=name-error\n"
  ],
  globalError: true
});
assert.deepEqual(apiStartupError.end, { status: "failed" });
assert.match(apiStartupError.output, /AUTH_E2E_API_PROGRESS stage=application-import/u);
assert.match(apiStartupError.output, /AUTH_E2E_API_STARTUP stage=route-registration category=name-error/u);
assert.match(apiStartupError.output, /AUTH_E2E_SETUP_ERROR category=webserver-setup component=api source=unknown line=0/u);
assert.doesNotMatch(apiStartupError.output, /\u001b|auth-e2e-api/u);

const apiExitReporter = exerciseReporter({
  serverOutput: "[auth-e2e-api] AUTH_E2E_API_PROGRESS stage=route-registration\n"
    + "[auth-e2e-api] AUTH_E2E_API_EXIT status=early stage=route-registration "
    + "exception=NameError category=unknown errno=none source=apps/platform_api/app/main.py "
    + "line=432 code=1 signal=none\n",
  globalError: true,
  globalErrorMessage: "config.webServer did not become ready. secret=do-not-project"
});
assert.deepEqual(apiExitReporter.end, { status: "failed" });
assert.match(apiExitReporter.output, /AUTH_E2E_API_PROGRESS stage=route-registration/u);
assert.match(apiExitReporter.output, /AUTH_E2E_API_EXIT status=early stage=route-registration exception=NameError category=unknown errno=none source=apps\/platform_api\/app\/main\.py line=432 code=1 signal=none/u);
assert.doesNotMatch(apiExitReporter.output, /do-not-project|secret=/u);

const parentStopReporter = exerciseReporter({
  serverOutput: "[auth-e2e-api] AUTH_E2E_API_PROGRESS stage=uvicorn-startup\n"
    + "[auth-e2e-api] AUTH_E2E_API_EXIT status=parent-stop stage=uvicorn-startup "
    + "exception=none category=unknown errno=none source=unknown line=0 code=none signal=SIGTERM\n",
  globalError: true,
  globalErrorMessage: "Process from config.webServer was not able to start. Exit code: 1"
});
assert.deepEqual(parentStopReporter.end, { status: "failed" });
assert.match(parentStopReporter.output, /AUTH_E2E_API_EXIT status=parent-stop stage=uvicorn-startup exception=none category=unknown errno=none source=unknown line=0 code=none signal=SIGTERM/u);
assert.match(parentStopReporter.output, /AUTH_E2E_SETUP_ERROR category=webserver-setup component=unknown source=unknown line=0/u);

const webServerBranches = [
  ["http://127.0.0.1:3199 is already used, config.webServer", "api", "already-in-use", "none"],
  ["Process from config.webServer was not able to start. Exit code: 17 secret-value=do-not-project", "unknown", "spawn-exit", "17"],
  ["Process from config.webServer exited early.", "unknown", "early-exit", "none"],
  ["Timed out waiting 45000ms from config.webServer.", "unknown", "timeout", "none"],
  ["config.webServer failed token=do-not-project", "unknown", "unknown", "none"]
];
for (const [message, component, branch, exit] of webServerBranches) {
  const outcome = exerciseReporter({ globalError: true, globalErrorMessage: message });
  assert.deepEqual(outcome.end, { status: "failed" });
  assert.match(
    outcome.output,
    new RegExp("AUTH_E2E_WEB_SERVER component=" + component + " branch=" + branch + " exit=" + exit, "u")
  );
  assert.doesNotMatch(outcome.output, /secret-value|do-not-project/u);
}

const pythonDiagnostics = createPythonDiagnosticParser(platformRoot);
const secretTraceback = [
  "AUTH_E2E_API_PROGRESS stage=application-import",
  "Traceback (most recent call last):",
  "  File \"" + path.join(platformRoot, "apps/platform_api/app/main.py") + "\", line 432, in create_app",
  "    raise NameError('password=secret-traceback-value')",
  "NameError: password=secret-exception-value token=secret-token-value",
  ""
].join("\n");
const projectedTraceback = pythonDiagnostics.consume(secretTraceback)
  + pythonDiagnostics.exit({ code: 1, signal: null });
assert.match(projectedTraceback, /AUTH_E2E_API_PROGRESS stage=application-import/u);
assert.match(projectedTraceback, /AUTH_E2E_API_EXIT status=early stage=application-import exception=NameError category=unknown errno=none source=apps\/platform_api\/app\/main\.py line=432 code=1 signal=none/u);
assert.doesNotMatch(projectedTraceback, /secret-traceback-value|secret-exception-value|secret-token-value|password=|token=/u);

const uvicornSystemExitDiagnostics = createPythonDiagnosticParser(platformRoot);
const projectedSystemExit = uvicornSystemExitDiagnostics.consume(
  "AUTH_E2E_API_PROGRESS stage=uvicorn-startup\n"
  + "AUTH_E2E_API_STARTUP status=failed stage=uvicorn-startup category=system-exit exit_code=1\n"
) + uvicornSystemExitDiagnostics.exit({ code: 1, signal: null });
assert.match(projectedSystemExit, /AUTH_E2E_API_STARTUP status=failed stage=uvicorn-startup category=system-exit exit_code=1/u);
assert.match(projectedSystemExit, /AUTH_E2E_API_EXIT status=early stage=uvicorn-startup exception=SystemExit category=uvicorn-system-exit errno=none source=unknown line=0 code=1 signal=none/u);

const uvicornBindDiagnostics = createPythonDiagnosticParser(platformRoot);
const projectedBindFailure = uvicornBindDiagnostics.consume(
  "AUTH_E2E_UVICORN_FAILURE category=bind-in-use exception=OSError errno=98\n"
);
assert.equal(projectedBindFailure, "AUTH_E2E_UVICORN_FAILURE category=bind-in-use exception=OSError errno=98\n");

const uvicornBindFixture = [
  "import asyncio, logging, socket, sys",
  `sys.path.insert(0, ${JSON.stringify(platformRoot)})`,
  "import uvicorn",
  "from tests.support.auth_lifecycle_e2e_server import _configure_safe_uvicorn_diagnostics, _uvicorn_failure_details",
  "logging.disable(logging.CRITICAL)",
  "held = socket.socket()",
  "held.bind((\"127.0.0.1\", 0))",
  "held.listen(1)",
  "async def app(scope, receive, send): return None",
  "port = held.getsockname()[1]",
  "assert _uvicorn_failure_details(OSError(98, \"private\"), \"private\") == (\"bind-in-use\", \"OSError\", 98)",
  "assert _uvicorn_failure_details(RuntimeError(\"private\"), \"private\") == (\"unknown\", \"RuntimeError\", None)",
  "assert _uvicorn_failure_details(SystemExit(1), \"private\") == (\"uvicorn-system-exit\", \"SystemExit\", None)",
  "config = uvicorn.Config(app, host=\"127.0.0.1\", port=port, log_config=None, log_level=\"error\", lifespan=\"off\")",
  "_configure_safe_uvicorn_diagnostics()",
  "try:",
  "    asyncio.run(uvicorn.Server(config).serve())",
  "except SystemExit as error:",
  "    raise SystemExit(0 if error.code == 1 else 4)",
  "raise SystemExit(5)",
  ""
].join("\n");
const uvicornBindRun = spawnSync(
  path.join(platformRoot, ".venv_platform", "bin", "python"),
  ["-I", "-B", "-c", uvicornBindFixture],
  { encoding: "utf8", timeout: 10_000, maxBuffer: 64 * 1024 }
);
assert.equal(uvicornBindRun.error, undefined, uvicornBindRun.error?.message);
assert.equal(uvicornBindRun.status, 0, uvicornBindRun.stderr);
assert.match(uvicornBindRun.stderr, /AUTH_E2E_UVICORN_FAILURE category=bind-in-use exception=OSError errno=(48|98|10048)/u);
assert.doesNotMatch(uvicornBindRun.stderr, /Address already in use|private|Traceback|secret|password|token/u);

const externalDiagnostics = createPythonDiagnosticParser(platformRoot);
externalDiagnostics.consume([
  "Traceback (most recent call last):",
  "  File \"/private/runtime/path.py\", line 44, in run",
  "SystemExit: 0",
  ""
].join("\n"));
const earlyZeroExit = externalDiagnostics.exit({ code: 0, signal: null });
assert.match(earlyZeroExit, /status=early .*exception=SystemExit category=uvicorn-system-exit errno=none source=dependency line=44 code=0/u);
assert.equal(shouldReportEarlyExit({ stopping: false, spawnFailed: false }), true);
assert.equal(shouldReportEarlyExit({ stopping: true, spawnFailed: false }), false);
assert.equal(shouldReportEarlyExit({ stopping: false, spawnFailed: true }), false);
assert.equal(shouldReportEarlyExit({ stopping: false, spawnFailed: false }), true);
assert.equal(shouldInitiateChildStop({
  stopping: false,
  childExited: false,
  exitCode: null,
  signalCode: null
}), true);
assert.equal(shouldInitiateChildStop({
  stopping: false,
  childExited: true,
  exitCode: 0,
  signalCode: null
}), false);
assert.equal(shouldInitiateChildStop({
  stopping: true,
  childExited: false,
  exitCode: null,
  signalCode: null
}), false);

assert.match(server, /os\.environ\.get\("GITHUB_ACTIONS"\) == "true"/u);
assert.match(server, /database_url\.path\.lstrip\("\/"\) == "platformdb_test"/u);
assert.match(server, /settings\.platform_turnstile_mode == "always"/u);
assert.match(server, /httpx\.MockTransport\(siteverify_fixture\)/u);
assert.match(server, /await verify_turnstile_token\(/u);
assert.match(server, /asyncio\.to_thread\(_send_email_message_sync/u);
assert.match(server, /session_residue/u);
assert.match(server, /audit_residue/u);
assert.doesNotMatch(server, /platform_turnstile_mode\s*=\s*"off"/u);
assert.match(spec, /auth\.email_verification\.confirm/u);
assert.match(spec, /auth\.password_reset\.confirm/u);
assert.match(spec, /wrong-hostname/u);
assert.match(spec, /wrong-action/u);
assert.match(spec, /missing-action/u);
assert.match(spec, /profile-password-change-success/u);
assert.match(spec, /cleanupComplete/u);
const discoveryPosition = hermetic.indexOf("run test:auth-lifecycle-e2e -- --list");
const buildPosition = hermetic.indexOf("run build");
const journeyPosition = hermetic.lastIndexOf("run test:auth-lifecycle-e2e");
const smokePosition = hermetic.indexOf("run test:smoke");
assert.ok(discoveryPosition >= 0 && discoveryPosition < buildPosition);
assert.ok(journeyPosition > buildPosition && journeyPosition !== discoveryPosition);
assert.ok(journeyPosition < smokePosition);
assert.equal((hermetic.match(/PLATFORM_AUTH_E2E_DISCOVERY_ONLY=1/gu) ?? []).length, 1);
assert.match(hermetic, /PLATFORM_AUTH_E2E_DISCOVERY_ONLY=1[\s\\\n]*"\$TOOLS_DIR\/platform_web_npm\.sh" run test:auth-lifecycle-e2e -- --list/u);
assert.match(hermetic, /run test:auth-lifecycle-e2e/u);

process.stdout.write("AUTH_E2E_CONTRACT status=passed\n");
