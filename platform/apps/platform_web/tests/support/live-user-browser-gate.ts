import type { BrowserContext, Page, Request } from "@playwright/test";
import { setTimeout as delay } from "node:timers/promises";

export const LIVE_USER_BROWSER_GATE_ATTACHMENT_NAME = "live-user-browser-gate-v3";
export const LIVE_USER_PAGE_ACTION_TIMEOUT_MS = 15_000;

const CSP_CONSOLE_PREFIX = "__platform_liveqa_csp_violation__:";
const REPORT_ONLY_FRAME_ANCESTORS_WARNING =
  "The Content Security Policy directive 'frame-ancestors' is ignored when delivered in a report-only policy.";
const MAX_EVENTS = 32;
const MAX_COUNT = 255;
const PAGE_POST_FETCH_STABLE_TURNS = 2;
const PAGE_POST_FETCH_QUIET_MS = 500;

type PendingPagePostFetch = {
  settled: Promise<void>;
  resolve: () => void;
};

const pendingPagePostFetches = new WeakMap<Page, Map<Request, PendingPagePostFetch>>();
const pagePostFetchGenerations = new WeakMap<Page, number>();

export type LiveUserBrowserGateKind =
  | "csp_violation"
  | "csp_console"
  | "forbidden_request"
  | "page_error"
  | "request_failed";
export type LiveUserBrowserGatePhase = "journey" | "logout";
export type LiveUserBrowserGateContext = "organizer" | "player" | "roster";
export type LiveUserBrowserGateCheckpoint =
  | "setup"
  | "profile"
  | "registration"
  | "ready_check"
  | "assignment"
  | "bracket"
  | "score"
  | "logout";
export type LiveUserBrowserGateOriginFamily =
  | "app_origin"
  | "google_ads"
  | "google_fundingchoices"
  | "google_csi"
  | "cloudflare_analytics"
  | "other_external";

type LiveUserBrowserGateCounts = Record<LiveUserBrowserGateKind, number>;
type LiveUserBrowserGateEvent = {
  kind: LiveUserBrowserGateKind;
  phase: LiveUserBrowserGatePhase;
  disposition?: "enforce" | "report_only" | "unknown";
  directive?: string;
  resource_type?: string;
  method?: string;
  route?: string;
  failure_class?: string;
  origin_family?: LiveUserBrowserGateOriginFamily;
  context_role?: LiveUserBrowserGateContext;
  checkpoint?: LiveUserBrowserGateCheckpoint;
};

export type LiveUserBrowserGateCapture = {
  phase: LiveUserBrowserGatePhase;
  checkpoint: LiveUserBrowserGateCheckpoint;
  failures: string[];
  counts: LiveUserBrowserGateCounts;
  counts_truncated: boolean;
  events_truncated: boolean;
  events: LiveUserBrowserGateEvent[];
};

export function createLiveUserBrowserGateCapture(): LiveUserBrowserGateCapture {
  return {
    phase: "journey",
    checkpoint: "setup",
    failures: [],
    counts: {
      csp_violation: 0,
      csp_console: 0,
      forbidden_request: 0,
      page_error: 0,
      request_failed: 0,
    },
    counts_truncated: false,
    events_truncated: false,
    events: [],
  };
}

function record(
  capture: LiveUserBrowserGateCapture,
  kind: LiveUserBrowserGateKind,
  details: Omit<LiveUserBrowserGateEvent, "kind" | "phase"> = {},
) {
  if (capture.counts[kind] < MAX_COUNT) capture.counts[kind] += 1;
  else capture.counts_truncated = true;
  if (capture.events.length >= MAX_EVENTS) {
    capture.events_truncated = true;
    return;
  }
  capture.events.push({ kind, phase: capture.phase, ...details });
}

function settlePagePostFetch(page: Page, request: Request) {
  const pending = pendingPagePostFetches.get(page)?.get(request);
  if (!pending) return;
  pendingPagePostFetches.get(page)?.delete(request);
  pagePostFetchGenerations.set(page, (pagePostFetchGenerations.get(page) ?? 0) + 1);
  pending.resolve();
}

function trackPagePostFetches(page: Page) {
  const pending = new Map<Request, PendingPagePostFetch>();
  pendingPagePostFetches.set(page, pending);
  page.on("request", (request) => {
    if (request.method() !== "POST" || request.resourceType() !== "fetch") return;
    let resolve!: () => void;
    const settled = new Promise<void>((complete) => {
      resolve = complete;
    });
    pending.set(request, { settled, resolve });
    pagePostFetchGenerations.set(page, (pagePostFetchGenerations.get(page) ?? 0) + 1);
  });
  page.on("requestfinished", (request) => settlePagePostFetch(page, request));
}

async function waitForPendingPagePostFetches(page: Page, deadline: number) {
  const pending = pendingPagePostFetches.get(page);
  const timeoutMessage = "Page navigation readiness exceeded its bounded POST fetch wait.";
  let stableEmptyTurns = 0;

  const withinDeadline = async <T>(operation: Promise<T>): Promise<T> => {
    const remaining = deadline - Date.now();
    if (remaining <= 0) throw new Error(timeoutMessage);
    let timeoutHandle: ReturnType<typeof setTimeout> | null = null;
    const timeout = new Promise<never>((_resolve, reject) => {
      timeoutHandle = setTimeout(() => reject(new Error(timeoutMessage)), remaining);
    });
    try {
      return await Promise.race([operation, timeout]);
    } finally {
      if (timeoutHandle !== null) clearTimeout(timeoutHandle);
    }
  };

  while (Date.now() < deadline) {
    const snapshot = pending ? [...pending.values()] : [];
    if (snapshot.length > 0) {
      await withinDeadline(Promise.all(snapshot.map((request) => request.settled)));
      stableEmptyTurns = 0;
      continue;
    }

    const generationBeforeTurn = pagePostFetchGenerations.get(page) ?? 0;
    if (stableEmptyTurns > 0 && page.url() !== "about:blank") {
      // The player's browser clock can advance before real network events arrive.
      // A POST starting or settling between the two fences invalidates both.
      await withinDeadline(delay(PAGE_POST_FETCH_QUIET_MS));
    }
    await withinDeadline(page.evaluate(async () => {
      const nextBrowserTask = () => new Promise<void>((resolve) => {
        const channel = new MessageChannel();
        channel.port1.onmessage = () => {
          channel.port1.close();
          channel.port2.close();
          resolve();
        };
        channel.port2.postMessage(null);
      });
      await nextBrowserTask();
      await nextBrowserTask();
    }));
    const pendingAfterTurn = pending ? pending.size : 0;
    const generationAfterTurn = pagePostFetchGenerations.get(page) ?? 0;
    if (pendingAfterTurn === 0 && generationAfterTurn === generationBeforeTurn) {
      stableEmptyTurns += 1;
      if (stableEmptyTurns >= PAGE_POST_FETCH_STABLE_TURNS) return;
    } else {
      stableEmptyTurns = 0;
    }
  }
  throw new Error(timeoutMessage);
}

/** Share one action deadline between page-local POST readiness and navigation. */
export async function navigatePageAfterPendingPostFetches<T>(
  page: Page,
  navigate: (timeoutMs: number) => Promise<T>,
): Promise<T> {
  const deadline = Date.now() + LIVE_USER_PAGE_ACTION_TIMEOUT_MS;
  await waitForPendingPagePostFetches(page, deadline);
  const remainingTimeoutMs = deadline - Date.now();
  if (remainingTimeoutMs <= 0) {
    throw new Error("Page navigation readiness exceeded its bounded POST fetch wait.");
  }
  return navigate(remainingTimeoutMs);
}

function safeDisposition(value: string): "enforce" | "report_only" | "unknown" {
  if (value === "enforce") return "enforce";
  if (value === "report") return "report_only";
  return "unknown";
}

function safeDirective(value: string): string {
  const directive = value.toLowerCase();
  const known = new Set([
    "base-uri", "connect-src", "default-src", "font-src", "form-action",
    "frame-ancestors", "frame-src", "img-src", "media-src", "object-src",
    "script-src", "style-src", "upgrade-insecure-requests",
  ]);
  return known.has(directive) ? directive : "other";
}

function safeMethod(value: string): string {
  return new Set(["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]).has(value)
    ? value
    : "OTHER";
}

function safeResourceType(value: string): string {
  return new Set([
    "document", "image", "stylesheet", "script", "font", "media", "xhr", "fetch",
  ]).has(value) ? value : "other";
}

function safeRoute(url: URL, expectedOrigin: string): string {
  if (url.origin !== expectedOrigin) return "external";
  if (url.pathname === "/") return "home";
  if (/^\/api\/v1\/sessions(?:\/|$)/u.test(url.pathname)) return "api_session";
  if (/^\/api\/v1\/profiles(?:\/|$)/u.test(url.pathname)) return "api_profile";
  if (/^\/api\/v1\/tournaments(?:\/|$)/u.test(url.pathname)) return "api_tournament";
  if (/^\/(?:profile|account)(?:\/|$)/u.test(url.pathname)) return "account";
  if (/^\/tournaments(?:\/|$)/u.test(url.pathname)) return "tournament";
  if (/^(?:\/_next\/|\/assets\/)/u.test(url.pathname)) return "static";
  return "other";
}

function safeOriginFamily(url: URL, expectedOrigin: string): LiveUserBrowserGateOriginFamily {
  if (url.origin === expectedOrigin) return "app_origin";
  const knownExternalOrigins: Record<string, LiveUserBrowserGateOriginFamily> = {
    "pagead2.googlesyndication.com": "google_ads",
    "googleads.g.doubleclick.net": "google_ads",
    "tpc.googlesyndication.com": "google_ads",
    "fundingchoicesmessages.google.com": "google_fundingchoices",
    "csi.gstatic.com": "google_csi",
    "static.cloudflareinsights.com": "cloudflare_analytics",
  };
  return knownExternalOrigins[url.hostname] ?? "other_external";
}

function safeFailureClass(value: string): string {
  if (/ERR_NAME_NOT_RESOLVED|ERR_DNS/u.test(value)) return "dns";
  if (/ERR_TIMED_OUT|ERR_CONNECTION_TIMED_OUT/u.test(value)) return "timeout";
  if (/ERR_CERT|ERR_SSL|ERR_TLS/u.test(value)) return "tls";
  if (/ERR_CONNECTION|ERR_ADDRESS_UNREACHABLE/u.test(value)) return "connection";
  if (/ERR_ABORTED/u.test(value)) return "aborted";
  if (value === "Load request cancelled") return "cancelled";
  return "other";
}

export async function installLiveUserBrowserGate(
  context: BrowserContext,
  label: string,
  expectedOrigin: string,
  capture: LiveUserBrowserGateCapture,
  confirmedMutations: Set<string>,
  contextRole: LiveUserBrowserGateContext,
) {
  await context.addInitScript((prefix) => {
    if (window.top !== window) return;
    document.addEventListener("securitypolicyviolation", (event) => {
      console.warn(
        `${prefix}${event.disposition.slice(0, 16)}:${event.effectiveDirective.slice(0, 64)}`,
      );
    });
  }, CSP_CONSOLE_PREFIX);

  context.on("request", (request) => {
    let parsed: URL;
    try {
      parsed = new URL(request.url());
    } catch {
      return;
    }
    if (
      parsed.hostname === "challenges.cloudflare.com"
      || (
        parsed.origin === expectedOrigin
        && ["/auth/login", "/auth/register", "/reset-password", "/verify-email"].includes(
          parsed.pathname,
        )
      )
    ) {
      record(capture, "forbidden_request", {
        resource_type: safeResourceType(request.resourceType()),
        method: safeMethod(request.method()),
        route: safeRoute(parsed, expectedOrigin),
      });
      capture.failures.push(`${label}:forbidden-auth-automation`);
    }
  });

  context.on("page", (page) => {
    trackPagePostFetches(page);
    page.on("console", (message) => {
      const text = message.text();
      if (text.startsWith(CSP_CONSOLE_PREFIX)) {
        const [disposition = "", directive = ""] = text
          .slice(CSP_CONSOLE_PREFIX.length)
          .split(":", 2);
        record(capture, "csp_violation", {
          disposition: safeDisposition(disposition),
          directive: safeDirective(directive),
        });
        capture.failures.push(`${label}:csp_violation`);
        return;
      }
      if (
        message.type() === "error"
        && /content security policy|refused to (?:execute|apply|load|connect)/iu.test(text)
        && text !== REPORT_ONLY_FRAME_ANCESTORS_WARNING
      ) {
        record(capture, "csp_console");
        capture.failures.push(`${label}:csp_console`);
      }
    });
    page.on("pageerror", () => {
      record(capture, "page_error");
      capture.failures.push(`${label}:page_error`);
    });
    page.on("requestfailed", (request) => {
      const errorText = request.failure()?.errorText ?? "failed";
      let route = "unknown";
      let parsedUrl: URL | null = null;
      try {
        const parsed = new URL(request.url());
        parsedUrl = parsed;
        route = safeRoute(parsed, expectedOrigin);
        const headers = request.headers();
        const isExpectedNextPrefetchAbort = (
          errorText === "net::ERR_ABORTED"
          && request.method() === "GET"
          && parsed.origin === expectedOrigin
          && (
            parsed.searchParams.has("_rsc")
            || headers.rsc === "1"
            || headers["next-router-prefetch"] === "1"
            || headers["next-router-segment-prefetch"] === "1"
          )
        );
        const isExpectedNavigationApiCancellation = (
          errorText === "Load request cancelled"
          && request.method() === "GET"
          && parsed.origin === expectedOrigin
          && ["/api/v1/content/support/status", "/api/v1/users/me"].includes(parsed.pathname)
        );
        const isConfirmedMutationTeardown = (
          errorText === "net::ERR_ABORTED"
          && parsed.origin === expectedOrigin
          && confirmedMutations.has(`${request.method()}:${parsed.pathname}`)
        );
        if (
          isExpectedNextPrefetchAbort
          || isExpectedNavigationApiCancellation
          || isConfirmedMutationTeardown
        ) {
          settlePagePostFetch(page, request);
          return;
        }
      } catch {
        route = "unknown";
      }
      record(capture, "request_failed", {
        resource_type: safeResourceType(request.resourceType()),
        method: safeMethod(request.method()),
        route,
        failure_class: safeFailureClass(errorText),
        origin_family: parsedUrl
          ? safeOriginFamily(parsedUrl, expectedOrigin)
          : "other_external",
        context_role: contextRole,
        checkpoint: capture.checkpoint,
      });
      capture.failures.push(`${label}:request_failed`);
      settlePagePostFetch(page, request);
    });
  });
}

export function liveUserBrowserGateAttachment(capture: LiveUserBrowserGateCapture) {
  return {
    schema: 3,
    coverage: "journey_logout_before_context_close",
    counts: capture.counts,
    counts_truncated: capture.counts_truncated,
    events_truncated: capture.events_truncated,
    events: capture.events,
  };
}
