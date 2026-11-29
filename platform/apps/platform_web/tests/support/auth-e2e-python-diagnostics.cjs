"use strict";

/* eslint @typescript-eslint/no-require-imports: "off" -- This CommonJS parser is test support. */

const path = require("node:path");

const SAFE_STAGES = new Set([
  "environment",
  "smtp-capture",
  "application-import",
  "settings-validation",
  "service-isolation",
  "app-creation",
  "route-registration",
  "control-file",
  "uvicorn-startup",
  "preflight",
  "startup"
]);
const SAFE_CATEGORIES = new Set([
  "module-missing",
  "module-import",
  "permission",
  "path-missing",
  "os-error",
  "value-error",
  "type-error",
  "name-error",
  "system-exit",
  "guard-or-runtime",
  "unexpected"
]);
const SAFE_EXCEPTIONS = new Set([
  "NameError",
  "ModuleNotFoundError",
  "ImportError",
  "RuntimeError",
  "ValueError",
  "TypeError",
  "OSError",
  "PermissionError",
  "FileNotFoundError",
  "AttributeError",
  "AssertionError",
  "SystemExit",
  "TimeoutError",
  "ConnectionError",
  "Exception",
  "ExceptionGroup"
]);
const SAFE_SIGNALS = new Set(["SIGTERM", "SIGKILL", "SIGINT", "SIGHUP"]);

function createPythonDiagnosticParser(root) {
  let buffer = "";
  let inTraceback = false;
  let lastStage = "startup";
  let lastException = "none";
  let lastSource = "unknown";
  let lastLine = 0;
  let lastCategory = "unknown";
  let lastErrno = "none";

  function sourceAlias(filename) {
    if (!path.isAbsolute(filename)) return "unknown";
    const relative = path.relative(root, path.resolve(filename)).replaceAll("\\", "/");
    if (relative.startsWith("../") || relative === ".." || path.isAbsolute(relative)) {
      return "dependency";
    }
    if (relative.startsWith("tests/support/")
        || relative.startsWith("apps/platform_api/")
        || relative.startsWith("python_packages/platform_infra/")
        || relative.startsWith("python_packages/platform_domain/")) {
      return relative;
    }
    return "dependency";
  }

  function consumeLine(line) {
    const progress = /^AUTH_E2E_API_PROGRESS stage=([a-z-]+)$/u.exec(line);
    if (progress && SAFE_STAGES.has(progress[1])) {
      lastStage = progress[1];
      return "AUTH_E2E_API_PROGRESS stage=" + lastStage + "\n";
    }
    const startup = /^AUTH_E2E_API_STARTUP status=failed stage=([a-z-]+) category=([a-z-]+)$/u
      .exec(line);
    if (startup && SAFE_STAGES.has(startup[1]) && SAFE_CATEGORIES.has(startup[2])) {
      lastStage = startup[1];
      lastException = startup[2];
      lastCategory = startup[2];
      return "AUTH_E2E_API_STARTUP status=failed stage=" + lastStage
        + " category=" + startup[2] + "\n";
    }
    const systemExit = /^AUTH_E2E_API_STARTUP status=failed stage=uvicorn-startup category=system-exit exit_code=([0-9]{1,3})$/u
      .exec(line);
    if (systemExit) {
      lastStage = "uvicorn-startup";
      lastException = "SystemExit";
      lastCategory = "uvicorn-system-exit";
      return "AUTH_E2E_API_STARTUP status=failed stage=uvicorn-startup "
        + "category=system-exit exit_code=" + systemExit[1] + "\n";
    }
    const uvicornFailure = /^AUTH_E2E_UVICORN_FAILURE category=(bind-in-use|bind-address-unavailable|app-import-failure|lifespan-failure|module-import|uvicorn-os-error|uvicorn-system-exit|unknown) exception=(ModuleNotFoundError|ImportError|OSError|PermissionError|FileNotFoundError|RuntimeError|ValueError|TypeError|SystemExit|other|none) errno=(none|[0-9]{1,5})$/u
      .exec(line);
    if (uvicornFailure) {
      lastStage = "uvicorn-startup";
      lastException = uvicornFailure[2];
      lastCategory = uvicornFailure[1];
      lastErrno = uvicornFailure[3];
      return "AUTH_E2E_UVICORN_FAILURE category=" + lastCategory
        + " exception=" + lastException + " errno=" + lastErrno + "\n";
    }
    if (line === "Traceback (most recent call last):") {
      inTraceback = true;
      lastException = "none";
      lastSource = "unknown";
      lastLine = 0;
      lastCategory = "unknown";
      lastErrno = "none";
      return "";
    }
    if (!inTraceback) return "";
    const frame = /^\s+File "([^"]+)", line ([0-9]{1,6}), in /u.exec(line);
    if (frame) {
      lastSource = sourceAlias(frame[1]);
      lastLine = Number(frame[2]);
      return "";
    }
    const exception = /^([A-Za-z_][A-Za-z0-9_]*)(?::|$)/u.exec(line);
    if (exception) {
      lastException = SAFE_EXCEPTIONS.has(exception[1]) ? exception[1] : "other";
      const errno = /\[Errno ([0-9]{1,5})\]/u.exec(line);
      if (errno) lastErrno = errno[1];
      if (lastException === "ModuleNotFoundError" || lastException === "ImportError") {
        lastCategory = "module-import";
      } else if (lastException === "SystemExit") {
        lastCategory = "uvicorn-system-exit";
      } else if (lastErrno === "98" || lastErrno === "48" || lastErrno === "10048") {
        lastCategory = "bind-in-use";
      } else if (lastErrno === "99" || lastErrno === "49" || lastErrno === "10049") {
        lastCategory = "bind-address-unavailable";
      } else if (lastStage === "uvicorn-startup" && lastException === "OSError") {
        lastCategory = "uvicorn-os-error";
      }
      inTraceback = false;
    }
    return "";
  }

  return {
    consume(chunk) {
      buffer += String(chunk);
      if (buffer.length > 8192) buffer = buffer.slice(-4096);
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      return lines.map(consumeLine).join("");
    },
    exit({ code, signal, status = "early" }) {
      if (buffer) {
        consumeLine(buffer);
        buffer = "";
      }
      const safeCode = Number.isInteger(code) && code >= 0 && code <= 255
        ? String(code)
        : "none";
      const safeSignal = SAFE_SIGNALS.has(signal) ? signal : signal ? "other" : "none";
      const safeStatus = status === "parent-stop" ? "parent-stop" : "early";
      return "AUTH_E2E_API_EXIT status=" + safeStatus + " stage=" + lastStage
        + " exception=" + lastException + " category=" + lastCategory
        + " errno=" + lastErrno + " source=" + lastSource + " line=" + lastLine
        + " code=" + safeCode + " signal=" + safeSignal + "\n";
    }
  };
}

function shouldReportEarlyExit({ stopping, spawnFailed }) {
  return !stopping && !spawnFailed;
}

function shouldInitiateChildStop({ stopping, childExited, exitCode, signalCode }) {
  return !stopping && !childExited && exitCode === null && signalCode === null;
}

module.exports = {
  createPythonDiagnosticParser,
  shouldInitiateChildStop,
  shouldReportEarlyExit
};
