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
const TEST_OUTCOMES = new Set(["expected", "unexpected", "flaky", "skipped"]);
const AUTH_DIAGNOSTIC_PREFIX = "[candidate-auth-diagnostic] ";
const AUTH_DIAGNOSTIC_MAX_BYTES = 768;
const HTTP_STATUS_BUCKETS = new Set(["1xx", "2xx", "3xx", "4xx", "5xx", "other"]);
const AUTH_DIAGNOSTIC_KEYS = new Set([
  "project",
  "session_cookie_present_before_get",
  "session_status",
  "session_status_bucket",
  "explicit_cookie_control_status",
  "explicit_cookie_control_status_bucket",
]);

function testIdentity(test) {
  try {
    const projectName = test.parent?.project?.()?.name ?? "unknown";
    const id = `${test.title}@${projectName}`;
    return REQUIRED.includes(id) ? { id, projectName } : null;
  } catch {
    return null;
  }
}

function statusBucket(status) {
  if (!Number.isSafeInteger(status) || status < 100 || status > 599) return "other";
  return `${Math.floor(status / 100)}xx`;
}

function validStatus(value, unavailable) {
  return (Number.isSafeInteger(value) && value >= 100 && value <= 599)
    || value === unavailable;
}

function writeAuthDiagnostic(line, identity) {
  if (!line.startsWith(AUTH_DIAGNOSTIC_PREFIX) || Buffer.byteLength(`${line}\n`, "utf8") > AUTH_DIAGNOSTIC_MAX_BYTES) return false;
  let payload;
  try {
    payload = JSON.parse(line.slice(AUTH_DIAGNOSTIC_PREFIX.length));
  } catch {
    return false;
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return false;
  const keys = Object.keys(payload);
  if (keys.length !== AUTH_DIAGNOSTIC_KEYS.size || keys.some((key) => !AUTH_DIAGNOSTIC_KEYS.has(key))) return false;
  if (payload.project !== identity.projectName || !PUBLIC_PROJECTS.includes(payload.project)
    || typeof payload.session_cookie_present_before_get !== "boolean"
    || !validStatus(payload.session_status, "invalid")
    || !validStatus(payload.explicit_cookie_control_status, "unavailable")) return false;
  const sessionBucket = statusBucket(payload.session_status);
  const controlBucket = payload.explicit_cookie_control_status === "unavailable"
    ? "unavailable"
    : statusBucket(payload.explicit_cookie_control_status);
  if (!HTTP_STATUS_BUCKETS.has(payload.session_status_bucket)
    || payload.session_status_bucket !== sessionBucket
    || (payload.explicit_cookie_control_status_bucket !== "unavailable"
      && !HTTP_STATUS_BUCKETS.has(payload.explicit_cookie_control_status_bucket))
    || payload.explicit_cookie_control_status_bucket !== controlBucket) return false;
  process.stdout.write(
    `[candidate-auth-diagnostic-safe] journey=${identity.id}`
    + ` project=${identity.projectName}`
    + ` session_cookie_present_before_get=${payload.session_cookie_present_before_get}`
    + ` session_status=${payload.session_status}`
    + ` session_status_bucket=${sessionBucket}`
    + ` explicit_cookie_control_status=${payload.explicit_cookie_control_status}`
    + ` explicit_cookie_control_status_bucket=${controlBucket}\n`,
  );
  return true;
}

function consumeAuthDiagnosticLines(state, text, identity) {
  let offset = 0;
  while (offset < text.length) {
    const newline = text.indexOf("\n", offset);
    const end = newline === -1 ? text.length : newline;
    const segment = text.slice(offset, end);
    if (!state.dropping) {
      const size = Buffer.byteLength(segment, "utf8");
      if (state.bytes + size + (newline === -1 ? 0 : 1) > AUTH_DIAGNOSTIC_MAX_BYTES) {
        state.line = "";
        state.bytes = 0;
        state.dropping = newline === -1;
      } else {
        state.line += segment;
        state.bytes += size;
        if (newline !== -1) {
          if (writeAuthDiagnostic(state.line, identity)) return true;
          state.line = "";
          state.bytes = 0;
        }
      }
    } else if (newline !== -1) {
      state.dropping = false;
    }
    if (newline === -1) break;
    offset = newline + 1;
  }
  return false;
}

function errorChains(result) {
  const errors = Array.isArray(result?.errors) ? result.errors.slice(0, 4) : [];
  if (!errors.length && result?.error && typeof result.error === "object") errors.push(result.error);
  return errors.map((root) => {
    const chain = [];
    const seen = new Set();
    let current = root;
    for (let depth = 0; depth < 4 && current && typeof current === "object" && !seen.has(current); depth += 1) {
      chain.push(current);
      seen.add(current);
      current = current.cause;
    }
    return chain;
  }).filter((chain) => chain.length > 0);
}

function errorText(chain) {
  const parts = [];
  let size = 0;
  for (const error of chain) {
    for (const value of [error?.message, error?.stack]) {
      if (typeof value !== "string" || size >= 8192) continue;
      const bounded = value.slice(0, 8192 - size);
      parts.push(bounded);
      size += bounded.length;
    }
  }
  return parts.join("\n");
}

function candidateSourceLocation(chain, expectedSourceFile) {
  if (typeof expectedSourceFile !== "string" || !path.isAbsolute(expectedSourceFile)) return null;
  const expected = path.normalize(expectedSourceFile);
  for (const error of chain) {
    const location = error?.location;
    if (!location || typeof location.file !== "string" || !path.isAbsolute(location.file)
      || path.normalize(location.file) !== expected
      || !Number.isSafeInteger(location.line) || location.line < 1 || location.line > 10000
      || !Number.isSafeInteger(location.column) || location.column < 1 || location.column > 2000) {
      continue;
    }
    return `candidate-acceptance.spec.ts:${location.line}:${location.column}`;
  }
  return null;
}

function classifyFailure(detail) {
  const families = [
    ["browsermissing", /executable.{0,100}(?:does not exist|doesn['’]t exist|not found|missing)|(?:does not exist|doesn['’]t exist|not found).{0,100}executable/iu],
    ["dependency", /missing dependencies to run browsers|shared libraries?.{0,100}not found|lib[\w+.-]+\.so(?:\.\d+)?|cannot open shared object file/iu],
    ["launch", /browserType\.launch|failed to launch (?:the )?browser|browser process.{0,80}(?:exit|closed)|launching browser/iu],
    ["tls", /ERR_CERT_|certificate.{0,80}(?:authority|invalid|trusted)|\bTLS\b|\bSSL_(?:PROTOCOL|HANDSHAKE)/iu],
    ["dns", /ERR_NAME_NOT_RESOLVED|ENOTFOUND|EAI_AGAIN|DNS_PROBE|name or service not known/iu],
    ["connection_refused", /ERR_CONNECTION_REFUSED|ECONNREFUSED|connection refused/iu],
    ["timeout", /timeout|timed out|ETIMEDOUT|deadline exceeded/iu],
    ["navigation", /page\.goto|navigation|net::ERR_(?:ABORTED|FAILED)/iu],
    ["assertion", /expect\(|AssertionError|expect.{0,100}(?:failed|expected)|to(?:Be|Have|Contain|Equal|Match|Throw)/iu],
    ["config", /configuration|config\.|no tests found|invalid.{0,80}(?:project|base.?url|config)/iu],
    ["connectivity", /net::ERR_|ECONNRESET|ENETUNREACH|socket hang up|fetch failed|network.{0,80}(?:error|failed)/iu],
  ];
  const family = families.find(([, pattern]) => pattern.test(detail))?.[0] ?? "other";
  let stage = "test_execution";
  if (["browsermissing", "dependency", "launch"].includes(family)) stage = "browser_startup";
  else if (["tls", "dns", "connection_refused", "navigation", "connectivity"].includes(family)) stage = "page_navigation";
  else if (family === "assertion") stage = "assertion";
  else if (family === "config") stage = "configuration";
  else if (family === "timeout" && /page\.goto|navigation/iu.test(detail)) stage = "page_navigation";
  return { stage, family };
}

function launchReason(detail) {
  const reasons = [
    ["sandbox_denied", /Chromium sandboxing failed|No usable sandbox!?|crbug\.com\/(?:357670|638180)/iu],
    ["namespace_denied", /(?:user )?namespaces?.{0,80}(?:disabled|blocked|not permitted|denied|failed)|namespace.{0,80}(?:not permitted|denied|failed)/iu],
    ["permission_denied", /operation not permitted|permission denied|access denied|\bEACCES\b|\bEPERM\b/iu],
    ["host_dependencies_missing", /Host system is missing dependencies to run browsers/iu],
    ["shared_library_missing", /shared libraries?.{0,100}(?:not found|cannot open)|lib[\w+.-]+\.so(?:\.\d+)?|cannot open shared object file/iu],
    ["executable_missing", /executable.{0,100}(?:does not exist|doesn['’]t exist|not found|missing)/iu],
    ["process_exit", /browser process.{0,80}(?:exit|closed)|process exited(?: with code)?|failed to launch browser process/iu],
  ];
  return reasons.find(([, pattern]) => pattern.test(detail))?.[0] ?? "unclassified";
}

function failureDetails(result, expectedSourceFile) {
  const candidates = errorChains(result).map((chain) => {
    const detail = errorText(chain);
    return {
      ...classifyFailure(detail),
      source: candidateSourceLocation(chain, expectedSourceFile),
      detail,
    };
  });
  const selected = candidates.find((candidate) => candidate.family !== "other" || candidate.source)
    ?? candidates[0];
  if (!selected) return { stage: "test_execution", family: "other" };
  const diagnostic = { stage: selected.stage, family: selected.family };
  if (selected.source) diagnostic.source = selected.source;
  if (selected.stage === "browser_startup") diagnostic.launchReason = launchReason(selected.detail);
  return diagnostic;
}

function caseOutcome(test) {
  try {
    const outcome = typeof test?.outcome === "function" ? test.outcome() : null;
    return TEST_OUTCOMES.has(outcome) ? outcome : "unknown";
  } catch {
    return "unknown";
  }
}

function isPassed(record) {
  return record.outcome === "passed"
    && record.expected === "passed"
    && record.caseOutcome === "expected"
    && record.retry === 0;
}

class CandidateQaReporter {
  constructor(options) {
    this.outputFile = options.outputFile;
    this.sourceSha = options.sourceSha;
    this.runId = options.runId;
    this.releaseSlug = options.releaseSlug;
    this.publicFixtureManifestSha256 = options.publicFixtureManifestSha256;
    this.publicSourceId = options.publicSourceId;
    this.candidateSourceFile = options.candidateSourceFile;
    this.tests = new Map();
    this.authDiagnosticBuffers = new Map();
    this.authDiagnosticsSeen = new Set();
  }

  onStdOut(chunk, test) {
    const identity = testIdentity(test);
    if (!identity || this.authDiagnosticsSeen.has(identity.id)) return;
    const text = Buffer.isBuffer(chunk) ? chunk.toString("utf8") : typeof chunk === "string" ? chunk : "";
    if (!text) return;
    const state = this.authDiagnosticBuffers.get(identity.id) ?? { line: "", bytes: 0, dropping: false };
    if (consumeAuthDiagnosticLines(state, text, identity)) {
      this.authDiagnosticBuffers.delete(identity.id);
      this.authDiagnosticsSeen.add(identity.id);
    } else if (state.line || state.dropping) {
      this.authDiagnosticBuffers.set(identity.id, state);
    } else {
      this.authDiagnosticBuffers.delete(identity.id);
    }
  }

  onTestEnd(test, result) {
    const projectName = test.parent?.project?.()?.name ?? "unknown";
    const title = `${test.title}@${projectName}`;
    this.authDiagnosticBuffers.delete(title);
    const outcome = result.status;
    const previous = this.tests.get(title);
    const diagnostic = outcome === "passed" && result.retry > 0 && previous
      ? previous.diagnostic
      : failureDetails(result, this.candidateSourceFile);
    this.tests.set(title, {
      outcome,
      expected: test.expectedStatus ?? result.expectedStatus ?? "unknown",
      caseOutcome: caseOutcome(test),
      retry: result.retry,
      diagnostic,
    });
  }

  async onEnd(result) {
    const outcomes = [...this.tests.entries()];
    const unexpectedTestIds = outcomes.some(([id]) => !REQUIRED.includes(id));
    const titleDigest = crypto.createHash("sha256")
      .update(JSON.stringify(outcomes.map(([id]) => id).sort()))
      .digest("hex");
    const counts = {
      total: outcomes.length,
      passed: outcomes.filter(([, value]) => isPassed(value)).length,
      failed: outcomes.filter(([, value]) => ["failed", "timedOut", "interrupted"].includes(value.outcome)
        || (value.outcome === "passed" && (value.expected !== "passed" || value.caseOutcome !== "expected")
          && value.caseOutcome !== "flaky")
        || value.caseOutcome === "unexpected").length,
      skipped: outcomes.filter(([, value]) => value.outcome === "skipped").length,
      flaky: outcomes.filter(([, value]) => value.outcome === "passed"
        && (value.retry > 0 || value.caseOutcome === "flaky")).length,
    };
    for (const id of REQUIRED) {
      const value = this.tests.get(id);
      if (!value) {
        process.stdout.write(`candidate-qa-failure: journey=${id} stage=test_discovery family=config\n`);
      } else if (!isPassed(value)) {
        const detail = value.outcome === "skipped" ? { stage: "test_discovery", family: "config" } : value.diagnostic;
        const source = detail.source ? ` source=${detail.source}` : "";
        const launchReason = detail.launchReason ? ` launch_reason=${detail.launchReason}` : "";
        process.stdout.write(`candidate-qa-failure: journey=${id} stage=${detail.stage} family=${detail.family}${source}${launchReason}\n`);
      }
    }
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
    process.stdout.write(`candidate-qa: ${report.status.toUpperCase()} total=${counts.total} passed=${counts.passed} failed=${counts.failed} skipped=${counts.skipped} flaky=${counts.flaky} unexpected_test_ids=${unexpectedTestIds}\n`);
  }
}

module.exports = CandidateQaReporter;
