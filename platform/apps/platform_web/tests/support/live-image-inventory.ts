import { expect, type Page } from "@playwright/test";

type FailureAttachmentOptions = {
  body: Buffer;
  contentType: "application/json";
};

export type BrowserRequestFailureEvidence = {
  schema: 1 | 2;
  coverage: "since_before_each";
  failure_phase: "body" | "hook" | "both" | "unknown";
  truncated: boolean;
  events: Array<{
    ordinal: number;
    resource_type:
      | "document"
      | "image"
      | "stylesheet"
      | "script"
      | "font"
      | "media"
      | "xhr"
      | "fetch"
      | "other"
      | "unknown";
    route_scope: "home" | "patch" | "tournaments" | "other" | "unknown";
    navigation_relation: "same" | "changed" | "unknown";
    failure_class: "dns" | "connection" | "timeout" | "tls" | "aborted" | "cancelled" | "other";
    duration_bucket: "<100ms" | "<1s" | "<5s" | ">=5s" | "unavailable";
  } | {
    ordinal: number;
    method: "DELETE" | "GET" | "HEAD" | "OPTIONS" | "OTHER" | "PATCH" | "POST" | "PUT";
    resource_type:
      | "document"
      | "image"
      | "stylesheet"
      | "script"
      | "font"
      | "media"
      | "xhr"
      | "fetch"
      | "other"
      | "unknown";
    route_scope: "home" | "patch" | "tournaments" | "other" | "unknown";
    failure_route_scope: "home" | "patch" | "tournaments" | "other" | "unknown";
    endpoint_family:
      | "api_content"
      | "api_patch_content"
      | "api_tournaments"
      | "api_users"
      | "api_other"
      | "same_origin_other"
      | "external"
      | "unknown";
    navigation_relation: "same" | "changed" | "unknown";
    navigation_phase: "none" | "pending_same_route" | "pending_route_change" | "unknown";
    failure_class: "dns" | "connection" | "timeout" | "tls" | "aborted" | "cancelled" | "other";
    duration_bucket: "<100ms" | "<1s" | "<5s" | ">=5s" | "unavailable";
  }>;
};
export type BrowserRequestFailureEventV2 = Extract<
  BrowserRequestFailureEvidence["events"][number],
  { method: string }
>;

export function classifyBrowserRequestFailure(
  value: string,
): BrowserRequestFailureEvidence["events"][number]["failure_class"] {
  if (/ERR_NAME_NOT_RESOLVED|ERR_DNS/iu.test(value)) return "dns";
  if (/ERR_CONNECTION|ERR_ADDRESS_UNREACHABLE|ERR_NETWORK_CHANGED/iu.test(value)) return "connection";
  if (/ERR_TIMED_OUT|ERR_CONNECTION_TIMEOUT/iu.test(value)) return "timeout";
  if (/ERR_CERT|ERR_SSL|ERR_TLS/iu.test(value)) return "tls";
  if (/ERR_ABORTED|NS_BINDING_ABORTED|Operation was aborted/iu.test(value)) return "aborted";
  if (/Load request cancelled|cancelled/iu.test(value)) return "cancelled";
  return "other";
}

export type BrowserNavigationIntent = {
  token: number;
  startedAt: number;
  sourceDocument: string | null;
  sourcePath: string;
  sourceNavigationEpoch: number;
  targetDocument: string;
  targetPath: string;
  committed: boolean;
  responseStatus: number | null;
  finalDocument: string | null;
  finalPath: string | null;
};

export type BrowserNavigationCancellation = {
  intentToken: number;
  method: string;
  resourceType: string;
  failureClass: BrowserRequestFailureEvidence["events"][number]["failure_class"];
  sameOrigin: boolean;
  mainFrameAtStart: boolean;
  navigationRequest: boolean;
  requestStartedAt: number | null;
  failedAt: number;
  sourceDocument: string | null;
  sourceNavigationEpoch: number | null;
};

export function browserNavigationDocument(value: string): string | null {
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return `${parsed.origin}${parsed.pathname}${parsed.search}`;
  } catch {
    return null;
  }
}

export function browserNavigationPath(value: string): string | null {
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.pathname;
  } catch {
    return null;
  }
}

export function isPotentialNavigationTeardownCancellation(
  cancellation: BrowserNavigationCancellation,
  intent: BrowserNavigationIntent | null,
): boolean {
  if (!intent) return false;
  let sameDocumentOrigin = false;
  if (intent.sourceDocument) {
    try {
      sameDocumentOrigin = new URL(intent.sourceDocument).origin === new URL(intent.targetDocument).origin;
    } catch {
      sameDocumentOrigin = false;
    }
  }
  return (
    sameDocumentOrigin
    && cancellation.sameOrigin
    && cancellation.mainFrameAtStart
    && !cancellation.navigationRequest
    && cancellation.method === "GET"
    && (cancellation.resourceType === "fetch" || cancellation.resourceType === "xhr")
    && (cancellation.failureClass === "aborted" || cancellation.failureClass === "cancelled")
    && cancellation.intentToken === intent.token
    && cancellation.requestStartedAt !== null
    && cancellation.requestStartedAt <= intent.startedAt
    && cancellation.failedAt >= intent.startedAt
    && cancellation.failedAt - intent.startedAt <= 1_000
    && cancellation.sourceDocument !== null
    && cancellation.sourceDocument === intent.sourceDocument
    && cancellation.sourceNavigationEpoch === intent.sourceNavigationEpoch
    && intent.sourceDocument !== intent.targetDocument
    && intent.sourcePath !== intent.targetPath
  );
}

export function isCausallyBoundNavigationTeardownCancellation(
  cancellation: BrowserNavigationCancellation,
  intent: BrowserNavigationIntent | null,
): boolean {
  return (
    isPotentialNavigationTeardownCancellation(cancellation, intent)
    && intent !== null
    && intent.committed
    && intent.responseStatus !== null
    && intent.responseStatus >= 200
    && intent.responseStatus < 300
    && intent.finalDocument === intent.targetDocument
    && intent.finalPath === intent.targetPath
  );
}

export type BrowserFailureAttachmentState = {
  imageInventoryRoutes: unknown[];
  attachedImageInventoryRoutes: Set<string>;
  requestFailureEvidence: BrowserRequestFailureEvidence;
  requestFailureEvidenceAttached: boolean;
};

export async function attachBrowserFailureEvidence(
  attach: (name: string, options: FailureAttachmentOptions) => Promise<void>,
  state: BrowserFailureAttachmentState,
): Promise<void> {
  for (const value of state.imageInventoryRoutes) {
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    const route = value as Record<string, unknown>;
    const routeName = route.route;
    if (typeof routeName !== "string" || state.attachedImageInventoryRoutes.has(routeName)) continue;
    try {
      await attach("live-image-inventory-evidence-v2", {
        body: Buffer.from(JSON.stringify(route), "ascii"),
        contentType: "application/json",
      });
      state.attachedImageInventoryRoutes.add(routeName);
    } catch {
      // Optional failure diagnostics must never replace the original assertion.
    }
  }

  if (!state.requestFailureEvidenceAttached) {
    try {
      const boundedEvidence = {
        ...state.requestFailureEvidence,
        events: [...state.requestFailureEvidence.events],
      };
      let body = Buffer.from(JSON.stringify(boundedEvidence), "ascii");
      while (body.length > 4 * 1024 && boundedEvidence.events.length > 0) {
        boundedEvidence.events.pop();
        boundedEvidence.truncated = true;
        body = Buffer.from(JSON.stringify(boundedEvidence), "ascii");
      }
      state.requestFailureEvidence = boundedEvidence;
      await attach(`live-browser-request-failures-v${boundedEvidence.schema}`, {
        body,
        contentType: "application/json",
      });
      state.requestFailureEvidenceAttached = true;
    } catch {
      // Optional failure diagnostics must never replace the original assertion.
    }
  }
}

export async function finalizeBrowserFailureEvidence(
  {
    attach,
    state,
    runAssertions,
    bodyFailureState,
  }: {
    attach: (name: string, options: FailureAttachmentOptions) => Promise<void>;
    state: BrowserFailureAttachmentState;
    runAssertions: () => void;
    bodyFailureState: "failed" | "passed" | "unknown";
  },
): Promise<void> {
  try {
    runAssertions();
  } catch (error) {
    state.requestFailureEvidence.failure_phase = bodyFailureState === "failed"
      ? "both"
      : bodyFailureState === "passed"
        ? "hook"
        : "unknown";
    await attachBrowserFailureEvidence(attach, state);
    throw error;
  }
  if (bodyFailureState !== "passed") {
    state.requestFailureEvidence.failure_phase = bodyFailureState === "failed" ? "body" : "unknown";
    await attachBrowserFailureEvidence(attach, state);
  }
}

export type LiveImageInventoryRow = {
  alt: string;
  currentSrc: string;
  loaded: boolean;
  source: string;
  srcSet: string;
  diagnostic: LiveImageDiagnostic;
};

export type LiveImageDiagnostic = {
  ordinal: number;
  generation: number;
  srcPresent: boolean;
  srcSetPresent: boolean;
  complete: boolean;
  naturalWidthPositive: boolean;
  currentSrcPresent: boolean;
  loading: "lazy" | "eager" | "unknown";
  viewportState: "intersecting" | "outside" | "unknown";
  scrollAttempted: boolean;
  requestState:
    | "not_observed"
    | "pending"
    | "response_received"
    | "request_finished"
    | "request_failed"
    | "ambiguous"
    | "unavailable";
  responseReceived: boolean | null;
  responseStatusClass: "none" | "2xx" | "3xx" | "4xx" | "5xx" | "other" | "ambiguous" | "unavailable";
  requestFinished: boolean | null;
  requestFailed: boolean | null;
  requestFailureClass: "none" | "dns" | "connection" | "timeout" | "tls" | "aborted" | "other" | "ambiguous" | "unavailable";
  cspState: "matched" | "not_observed" | "ambiguous" | "unavailable";
  cspImageBlockCount: number;
  terminalDurationBucket:
    | "<100ms"
    | "<1s"
    | "<5s"
    | ">=5s"
    | "not_observed"
    | "ambiguous"
    | "unavailable";
};

export type LiveImageInventoryResult = {
  images: LiveImageInventoryRow[];
  complete: boolean;
  scrollAttempts: number;
  observationCoverage: {
    networkState: "captured" | "truncated" | "unavailable";
    cspState: "captured" | "truncated" | "unavailable";
    unmatchedCspCount: number;
    cspEventsTruncated: boolean;
  };
};

type CollectLiveImageInventoryOptions = {
  route: string;
  waitForContent: () => Promise<void>;
  timeoutMs?: number;
};

type ImageInventoryWindow = Window & {
  __oldsparkyLiveImageInventory?: {
    ids: WeakMap<HTMLImageElement, number>;
    scrolledSources: WeakMap<HTMLImageElement, string>;
    signatures: WeakMap<HTMLImageElement, string>;
    generations: WeakMap<HTMLImageElement, number>;
    sourceSignatureHistory: WeakMap<HTMLImageElement, Set<string>>;
    currentSrcHistory: WeakMap<HTMLImageElement, Set<string>>;
    viewportOpportunities: WeakMap<HTMLImageElement, string>;
    sourceHistoryTruncated: WeakSet<HTMLImageElement>;
    sourceJoinAmbiguous: WeakSet<HTMLImageElement>;
    sourceHistoryBytes: number;
    nextId: number;
  };
  __platformCspViolations?: Array<{
    blockedURI: string;
    effectiveDirective: string;
  }>;
  __platformCspViolationsTruncated?: boolean;
};

type ImageRequestObservation = {
  url: string;
  startedAt: number;
  responseStatus: number | null;
  terminalAt: number | null;
  failureClass: LiveImageDiagnostic["requestFailureClass"];
  finished: boolean;
  failed: boolean;
};

type ImageRequestStartWaiter = {
  urls: Set<string>;
  resolve: () => void;
};

const MAX_IMAGE_DIAGNOSTIC_EVENTS = 64;
const MAX_IMAGE_REQUEST_START_URLS = 512;
const MAX_IMAGE_SOURCE_VALUE_CHARS = 2_048;
const MAX_IMAGE_SOURCE_HISTORY = 8;
const MAX_IMAGE_SOURCE_HISTORY_BYTES = 32 * 1024;
const MAX_IMAGE_REQUEST_URL_CHARS = 2_048;
const MAX_IMAGE_REQUEST_URL_BYTES = 32 * 1024;

function imageRequestFailureClass(errorText: string): LiveImageDiagnostic["requestFailureClass"] {
  if (/ERR_NAME_NOT_RESOLVED|ERR_DNS/iu.test(errorText)) return "dns";
  if (/ERR_CONNECTION|ERR_ADDRESS_UNREACHABLE|ERR_NETWORK_CHANGED/iu.test(errorText)) return "connection";
  if (/ERR_TIMED_OUT|ERR_CONNECTION_TIMEOUT/iu.test(errorText)) return "timeout";
  if (/ERR_CERT|ERR_SSL|ERR_TLS/iu.test(errorText)) return "tls";
  if (/ERR_ABORTED|cancelled/iu.test(errorText)) return "aborted";
  return "other";
}

function imageStatusClass(status: number): LiveImageDiagnostic["responseStatusClass"] {
  if (status >= 200 && status < 300) return "2xx";
  if (status >= 300 && status < 400) return "3xx";
  if (status >= 400 && status < 500) return "4xx";
  if (status >= 500 && status < 600) return "5xx";
  return "other";
}

function imageDurationBucket(durationMs: number): LiveImageDiagnostic["terminalDurationBucket"] {
  if (durationMs < 100) return "<100ms";
  if (durationMs < 1_000) return "<1s";
  if (durationMs < 5_000) return "<5s";
  return ">=5s";
}

export async function collectLiveImageInventory(
  page: Page,
  { route, waitForContent, timeoutMs = 30_000 }: CollectLiveImageInventoryOptions,
): Promise<LiveImageInventoryResult> {
  const requests = new Map<import("@playwright/test").Request, ImageRequestObservation>();
  const requestStartUrls = new Set<string>();
  const requestStartWaiters = new Set<ImageRequestStartWaiter>();
  let networkEventsTruncated = false;
  let requestStartCoverageOverflow = false;
  let requestStartUrlBytes = 0;
  let requestDetailUrlBytes = 0;
  const onRequest = (request: import("@playwright/test").Request) => {
    if (request.resourceType() !== "image") return;
    const url = request.url();
    for (const waiter of requestStartWaiters) {
      if (waiter.urls.has(url)) waiter.resolve();
    }
    if (!requestStartUrls.has(url)) {
      if (
        requestStartUrls.size >= MAX_IMAGE_REQUEST_START_URLS
        || url.length > MAX_IMAGE_REQUEST_URL_CHARS
        || requestStartUrlBytes + url.length > MAX_IMAGE_REQUEST_URL_BYTES
      ) {
        networkEventsTruncated = true;
        requestStartCoverageOverflow = true;
      } else {
        requestStartUrls.add(url);
        requestStartUrlBytes += url.length;
      }
    }
    if (
      requests.size >= MAX_IMAGE_DIAGNOSTIC_EVENTS
      || url.length > MAX_IMAGE_REQUEST_URL_CHARS
      || requestDetailUrlBytes + url.length > MAX_IMAGE_REQUEST_URL_BYTES
    ) {
      networkEventsTruncated = true;
      return;
    }
    requestDetailUrlBytes += url.length;
    requests.set(request, {
      url,
      startedAt: performance.now(),
      responseStatus: null,
      terminalAt: null,
      failureClass: "none",
      finished: false,
      failed: false,
    });
  };
  const onResponse = (response: import("@playwright/test").Response) => {
    const observation = requests.get(response.request());
    if (observation) observation.responseStatus = response.status();
  };
  const onRequestFinished = (request: import("@playwright/test").Request) => {
    const observation = requests.get(request);
    if (observation) {
      observation.finished = true;
      observation.terminalAt = performance.now();
    }
  };
  const onRequestFailed = (request: import("@playwright/test").Request) => {
    const observation = requests.get(request);
    if (observation) {
      observation.failed = true;
      observation.terminalAt = performance.now();
      observation.failureClass = imageRequestFailureClass(request.failure()?.errorText ?? "");
    }
  };
  page.on("request", onRequest);
  page.on("response", onResponse);
  page.on("requestfinished", onRequestFinished);
  page.on("requestfailed", onRequestFailed);
  const removeRequestListeners = () => {
    page.off("request", onRequest);
    page.off("response", onResponse);
    page.off("requestfinished", onRequestFinished);
    page.off("requestfailed", onRequestFailed);
  };

  try {
    await waitForContent();
  } catch (error) {
    removeRequestListeners();
    throw error;
  }
  await page.evaluate(() => {
    const target = window as ImageInventoryWindow;
    target.__oldsparkyLiveImageInventory ??= {
      ids: new WeakMap<HTMLImageElement, number>(),
      scrolledSources: new WeakMap<HTMLImageElement, string>(),
      signatures: new WeakMap<HTMLImageElement, string>(),
      generations: new WeakMap<HTMLImageElement, number>(),
      sourceSignatureHistory: new WeakMap<HTMLImageElement, Set<string>>(),
      currentSrcHistory: new WeakMap<HTMLImageElement, Set<string>>(),
      viewportOpportunities: new WeakMap<HTMLImageElement, string>(),
      sourceHistoryTruncated: new WeakSet<HTMLImageElement>(),
      sourceJoinAmbiguous: new WeakSet<HTMLImageElement>(),
      sourceHistoryBytes: 0,
      nextId: 0,
    };
  });

  const deadline = performance.now() + timeoutMs;
  const imageLocator = page.locator("img");
  let previousSignature = "";
  let stablePasses = 0;
  let scrollAttempts = 0;
  let snapshot: Array<{
    id: number;
    generation: number;
    alt: string;
    currentSrc: string;
    loaded: boolean;
    source: string;
    sourceSet: string;
    srcPresent: boolean;
    srcSetPresent: boolean;
    sourceJoinAmbiguous: boolean;
    sourceHistoryTruncated: boolean;
    complete: boolean;
    naturalWidthPositive: boolean;
    loading: "lazy" | "eager" | "unknown";
    viewportState: "intersecting" | "outside" | "unknown";
    scrollAttempted: boolean;
  }> = [];
  let coverage: LiveImageInventoryResult["observationCoverage"] = {
    networkState: "captured",
    cspState: "unavailable",
    unmatchedCspCount: 0,
    cspEventsTruncated: false,
  };
  const observedAt = () => performance.now();
  const hasObservedRequest = (urls: string[]) => urls.some((url) => (
    requestStartUrls.has(url)
  ));
  const waitForImageRequestStart = (urls: string[], timeoutMs: number) => {
    const candidates = new Set(urls.filter(Boolean));
    if (candidates.size === 0 || hasObservedRequest([...candidates]) || timeoutMs <= 0) {
      return Promise.resolve();
    }
    return new Promise<void>((resolve) => {
      let settled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        requestStartWaiters.delete(waiter);
        resolve();
      };
      const waiter: ImageRequestStartWaiter = { urls: candidates, resolve: finish };
      const timer = setTimeout(finish, timeoutMs);
      requestStartWaiters.add(waiter);
    });
  };
  const waitForImageSourceOrLoad = (
    image: import("@playwright/test").ElementHandle,
    timeoutMs: number,
  ) => image.evaluate((element, maxWaitMs) => new Promise<void>((resolve) => {
    const imageElement = element as HTMLImageElement;
    let settled = false;
    let observer: MutationObserver | null = null;
    let frameId = 0;
    const hasResponsiveCandidate = () => imageElement.hasAttribute("srcset")
      || Boolean(imageElement.closest("picture")?.querySelector("source[srcset]"));
    const candidateReady = () => Boolean(imageElement.currentSrc)
      || (imageElement.hasAttribute("src") && !hasResponsiveCandidate())
      || (imageElement.complete && imageElement.naturalWidth > 0);
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      cancelAnimationFrame(frameId);
      observer?.disconnect();
      imageElement.removeEventListener("load", finish);
      imageElement.removeEventListener("error", finish);
      resolve();
    };
    const timer = window.setTimeout(finish, maxWaitMs);
    observer = new MutationObserver(() => {
      if (candidateReady()) finish();
    });
    observer.observe(imageElement, { attributes: true, attributeFilter: ["src", "srcset"] });
    const picture = imageElement.closest("picture");
    if (picture) {
      observer.observe(picture, {
        attributes: true,
        attributeFilter: ["srcset", "media"],
        childList: true,
        subtree: true,
      });
    }
    imageElement.addEventListener("load", finish, { once: true });
    imageElement.addEventListener("error", finish, { once: true });
    const waitForCandidate = () => {
      if (candidateReady()) finish();
      else frameId = requestAnimationFrame(waitForCandidate);
    };
    waitForCandidate();
  }), timeoutMs);
  const waitForViewportOpportunity = (
    image: import("@playwright/test").ElementHandle,
    timeoutMs: number,
  ) => image.evaluate((element, options) => new Promise<boolean>((resolve) => {
      const imageElement = element as HTMLImageElement;
      let settled = false;
      let observer: IntersectionObserver | null = null;
      const finish = (visible: boolean) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        observer?.disconnect();
        resolve(visible);
      };
      const timer = window.setTimeout(() => finish(false), options.timeoutMs);
      if (!imageElement.isConnected) {
        finish(false);
        return;
      }
      observer = new IntersectionObserver((entries) => {
        if (entries.some((entry) => (
          entry.target === imageElement && entry.isIntersecting && entry.intersectionRatio > 0
        ))) {
          const state = (window as ImageInventoryWindow).__oldsparkyLiveImageInventory;
          const currentSource = `${imageElement.getAttribute("src") ?? ""}\0${imageElement.getAttribute("srcset") ?? ""}\0${imageElement.currentSrc}`;
          const currentCandidateKnown = imageElement.currentSrc
            || (imageElement.hasAttribute("src")
              && !imageElement.hasAttribute("srcset")
              && !imageElement.closest("picture")?.querySelector("source[srcset]"));
          if (state && currentCandidateKnown) {
            state.viewportOpportunities.set(imageElement, currentSource);
            state.scrolledSources.set(imageElement, currentSource);
          }
          finish(true);
        }
      }, { threshold: [0] });
      observer.observe(imageElement);
    }), { timeoutMs });
  const captureImages = async (): Promise<LiveImageInventoryRow[]> => {
    const rawCsp = await page.evaluate(() => {
      const target = window as ImageInventoryWindow;
      return {
        events: target.__platformCspViolations ?? null,
        truncated: target.__platformCspViolationsTruncated === true,
      };
    }).catch(() => ({ events: null, truncated: false }));
    const cspEvents = rawCsp.events;
    coverage = {
      networkState: networkEventsTruncated ? "truncated" : "captured",
      cspState: cspEvents === null ? "unavailable" : rawCsp.truncated ? "truncated" : "captured",
      unmatchedCspCount: 0,
      cspEventsTruncated: rawCsp.truncated,
    };
    const currentSrcCounts = new Map<string, number>();
    for (const image of snapshot) {
      if (image.currentSrc) {
        currentSrcCounts.set(image.currentSrc, (currentSrcCounts.get(image.currentSrc) ?? 0) + 1);
      }
    }
    const requestsByUrl = new Map<string, ImageRequestObservation[]>();
    for (const request of requests.values()) {
      const matching = requestsByUrl.get(request.url) ?? [];
      matching.push(request);
      requestsByUrl.set(request.url, matching);
    }
    const currentImageRows = snapshot.map((image) => ({
      image,
      currentImageMatches: currentSrcCounts.get(image.currentSrc) ?? 0,
      matchingRequests: image.currentSrc ? requestsByUrl.get(image.currentSrc) ?? [] : [],
    }));
    const normalizedCspEvents = (cspEvents ?? []).filter((event) => (
      event.effectiveDirective === "img-src" || event.effectiveDirective === "default-src"
    ));
    const cspMatches = new Map<number, number>();
    for (const event of normalizedCspEvents) {
      let blockedUrl: URL | null = null;
      try {
        blockedUrl = new URL(event.blockedURI);
      } catch {
        // A non-URL CSP value cannot be safely joined to an image.
      }
      const matching = blockedUrl
        ? currentImageRows.filter(({ image }) => {
          try {
            const current = new URL(image.currentSrc);
            return current.origin === blockedUrl?.origin && current.pathname === blockedUrl?.pathname;
          } catch {
            return false;
          }
        })
        : [];
      if (
        matching.length === 1
        && !matching[0].image.sourceJoinAmbiguous
        && !matching[0].image.sourceHistoryTruncated
      ) {
        const ordinal = matching[0].image.id;
        cspMatches.set(ordinal, Math.min(
          MAX_IMAGE_DIAGNOSTIC_EVENTS,
          (cspMatches.get(ordinal) ?? 0) + 1,
        ));
      } else {
        coverage.unmatchedCspCount = Math.min(
          MAX_IMAGE_DIAGNOSTIC_EVENTS,
          coverage.unmatchedCspCount + 1,
        );
      }
    }
    const now = observedAt();
    return currentImageRows.map(({ image, currentImageMatches, matchingRequests }) => {
      const uriJoinIsAmbiguous = (
        currentImageMatches > 1
        || matchingRequests.length > 1
        || image.sourceJoinAmbiguous
      );
      let requestState: LiveImageDiagnostic["requestState"];
      let responseReceived: boolean | null;
      let responseStatusClass: LiveImageDiagnostic["responseStatusClass"];
      let requestFinished: boolean | null;
      let requestFailed: boolean | null;
      let requestFailureClass: LiveImageDiagnostic["requestFailureClass"];
      let terminalDurationBucket: LiveImageDiagnostic["terminalDurationBucket"];
      if (!image.currentSrc) {
        requestState = "unavailable";
        responseReceived = null;
        responseStatusClass = "unavailable";
        requestFinished = null;
        requestFailed = null;
        requestFailureClass = "unavailable";
        terminalDurationBucket = "unavailable";
      } else if (uriJoinIsAmbiguous || image.sourceHistoryTruncated || networkEventsTruncated) {
        const unavailable = image.sourceHistoryTruncated || networkEventsTruncated;
        requestState = unavailable ? "unavailable" : "ambiguous";
        responseReceived = null;
        responseStatusClass = unavailable ? "unavailable" : "ambiguous";
        requestFinished = null;
        requestFailed = null;
        requestFailureClass = unavailable ? "unavailable" : "ambiguous";
        terminalDurationBucket = unavailable ? "unavailable" : "ambiguous";
      } else if (matchingRequests.length === 0) {
        requestState = "not_observed";
        responseReceived = false;
        responseStatusClass = "none";
        requestFinished = false;
        requestFailed = false;
        requestFailureClass = "none";
        terminalDurationBucket = "not_observed";
      } else {
        const request = matchingRequests[0];
        responseReceived = request.responseStatus !== null;
        responseStatusClass = responseReceived
          ? imageStatusClass(request.responseStatus as number)
          : "none";
        requestFinished = request.finished;
        requestFailed = request.failed;
        requestFailureClass = request.failed ? request.failureClass : "none";
        requestState = request.failed
          ? "request_failed"
          : request.finished
            ? "request_finished"
            : responseReceived
              ? "response_received"
              : "pending";
        terminalDurationBucket = imageDurationBucket(
          Math.max(0, (request.terminalAt ?? now) - request.startedAt),
        );
      }
      const cspImageBlockCount = cspMatches.get(image.id) ?? 0;
      const cspState: LiveImageDiagnostic["cspState"] = !image.currentSrc
        ? "unavailable"
        : coverage.cspState === "unavailable" || image.sourceHistoryTruncated
        ? "unavailable"
        : currentImageMatches > 1 || image.sourceJoinAmbiguous
          ? "ambiguous"
          : cspImageBlockCount > 0
            ? "matched"
            : coverage.cspEventsTruncated
              ? "ambiguous"
              : "not_observed";
      return {
        alt: image.alt,
        currentSrc: image.currentSrc,
        loaded: image.loaded,
        source: image.source,
        srcSet: image.sourceSet,
        diagnostic: {
          ordinal: image.id,
          generation: image.generation,
          srcPresent: image.srcPresent,
          srcSetPresent: image.srcSetPresent,
          complete: image.complete,
          naturalWidthPositive: image.naturalWidthPositive,
          currentSrcPresent: Boolean(image.currentSrc),
          loading: image.loading,
          viewportState: image.viewportState,
          scrollAttempted: image.scrollAttempted,
          requestState,
          responseReceived,
          responseStatusClass,
          requestFinished,
          requestFailed,
          requestFailureClass,
          cspState,
          cspImageBlockCount,
          terminalDurationBucket,
        },
      };
    });
  };

  while (performance.now() < deadline) {
    const handles = await imageLocator.elementHandles();
    for (const imageHandle of handles) {
      if (performance.now() >= deadline) break;
      let shouldScroll = false;
      try {
        const imageState = await imageHandle.evaluate((element) => {
          const image = element as HTMLImageElement;
          const state = (window as ImageInventoryWindow).__oldsparkyLiveImageInventory;
          if (!state) return null;
          if (!state.ids.has(image)) {
            state.nextId += 1;
            state.ids.set(image, state.nextId);
          }
          const source = `${image.getAttribute("src") ?? ""}\0${image.getAttribute("srcset") ?? ""}\0${image.currentSrc}`;
          return {
            source,
            loaded: image.complete && image.naturalWidth > 0,
            viewportOpportunityObserved: state.viewportOpportunities.get(image) === source,
            urls: image.currentSrc
              ? [image.currentSrc]
              : image.hasAttribute("srcset") || image.closest("picture")?.querySelector("source[srcset]")
                ? []
                : [image.src].filter(Boolean),
            sourceChanged: state.scrolledSources.get(image) !== source,
          };
        });
        if (!imageState) continue;
        const requestStarted = hasObservedRequest(imageState.urls);
        shouldScroll = !imageState.loaded
          && (
            imageState.sourceChanged
            || !imageState.viewportOpportunityObserved
            || (!requestStarted && !requestStartCoverageOverflow)
          );
        if (shouldScroll) {
          const opportunityStartedAt = performance.now();
          await imageHandle.evaluate((element) => {
            const image = element as HTMLImageElement;
            const state = (window as ImageInventoryWindow).__oldsparkyLiveImageInventory;
            if (!state) return;
            state.scrolledSources.set(
              image,
              `${image.getAttribute("src") ?? ""}\0${image.getAttribute("srcset") ?? ""}\0${image.currentSrc}`,
            );
          });
          await imageHandle.evaluate((element) => {
            (element as HTMLImageElement).scrollIntoView({
              behavior: "instant",
              block: "center",
              inline: "nearest",
            });
          });
          scrollAttempts += 1;
          const opportunityMs = Math.min(
            1_000,
            Math.max(0, (deadline - performance.now()) / Math.max(1, handles.length)),
          );
          const visible = await waitForViewportOpportunity(
            imageHandle,
            Math.min(250, opportunityMs),
          ).catch(() => false);
          if (visible && !imageState.loaded) {
            let urls = await imageHandle.evaluate((element) => {
              const image = element as HTMLImageElement;
              return image.currentSrc
                ? [image.currentSrc]
                : image.hasAttribute("srcset") || image.closest("picture")?.querySelector("source[srcset]")
                  ? []
                  : [image.src].filter(Boolean);
            }).catch(() => []);
            if (urls.length === 0) {
              await waitForImageSourceOrLoad(
                imageHandle,
                Math.max(
                  0,
                  Math.min(
                    opportunityMs - (performance.now() - opportunityStartedAt),
                    deadline - performance.now(),
                  ),
                ),
              ).catch(() => undefined);
              urls = await imageHandle.evaluate((element) => {
                const image = element as HTMLImageElement;
                return image.currentSrc
                  ? [image.currentSrc]
                  : image.hasAttribute("srcset") || image.closest("picture")?.querySelector("source[srcset]")
                    ? []
                    : [image.src].filter(Boolean);
              }).catch(() => []);
            }
            const requestWaitMs = Math.max(
              0,
              Math.min(
                opportunityMs - (performance.now() - opportunityStartedAt),
                deadline - performance.now(),
              ),
            );
            if (!hasObservedRequest(urls)) {
              await waitForImageRequestStart(urls, requestWaitMs);
            }
          }
        }
      } catch {
        // A replaced node is rediscovered on the next bounded pass.
      }
    }

    snapshot = await imageLocator.evaluateAll((elements, limits) => {
      const state = (window as ImageInventoryWindow).__oldsparkyLiveImageInventory;
      return elements.map((element) => {
        const image = element as HTMLImageElement;
        if (state && !state.ids.has(image)) {
          state.nextId += 1;
          state.ids.set(image, state.nextId);
        }
        const signature = `${image.getAttribute("src") ?? ""}\0${image.getAttribute("srcset") ?? ""}\0${image.currentSrc}`;
        let generation = state?.generations.get(image) ?? 1;
        const previous = state?.signatures.get(image);
        let sourceJoinAmbiguous = state?.sourceJoinAmbiguous.has(image) ?? false;
        let sourceHistoryTruncated = state?.sourceHistoryTruncated.has(image) ?? false;
        if (state) {
          const signatureHistory = state.sourceSignatureHistory.get(image) ?? new Set<string>();
          const currentSrcHistory = state.currentSrcHistory.get(image) ?? new Set<string>();
          const sourceChanged = previous !== undefined && previous !== signature;
          if (sourceChanged) {
            generation += 1;
            if (signatureHistory.has(signature) || (image.currentSrc && currentSrcHistory.has(image.currentSrc))) {
              sourceJoinAmbiguous = true;
              state.sourceJoinAmbiguous.add(image);
            }
          }
          const historyBytes = signature.length + image.currentSrc.length;
          if (
            signature.length > limits.maxValueChars
            || image.currentSrc.length > limits.maxValueChars
            || signatureHistory.size >= limits.maxHistoryEntries
            || currentSrcHistory.size >= limits.maxHistoryEntries
            || state.sourceHistoryBytes + historyBytes > limits.maxHistoryBytes
          ) {
            if (!signatureHistory.has(signature) || !currentSrcHistory.has(image.currentSrc)) {
              sourceHistoryTruncated = true;
              state.sourceHistoryTruncated.add(image);
            }
          } else {
            if (!signatureHistory.has(signature)) state.sourceHistoryBytes += signature.length;
            signatureHistory.add(signature);
            if (image.currentSrc && !currentSrcHistory.has(image.currentSrc)) {
              state.sourceHistoryBytes += image.currentSrc.length;
              currentSrcHistory.add(image.currentSrc);
            }
          }
          state.sourceSignatureHistory.set(image, signatureHistory);
          state.currentSrcHistory.set(image, currentSrcHistory);
        }
        if (state) {
          state.signatures.set(image, signature);
          state.generations.set(image, generation);
        }
        const rect = image.getBoundingClientRect();
        const viewportState = rect.width > 0 && rect.height > 0
          ? rect.bottom >= 0 && rect.right >= 0 && rect.top <= window.innerHeight && rect.left <= window.innerWidth
            ? "intersecting" as const
            : "outside" as const
          : "unknown" as const;
        return {
          id: state?.ids.get(image) ?? 0,
          generation,
          sourceJoinAmbiguous,
          sourceHistoryTruncated,
          alt: image.alt,
          currentSrc: image.currentSrc,
          loaded: image.complete && image.naturalWidth > 0,
          source: image.getAttribute("src") ?? "",
          sourceSet: image.getAttribute("srcset") ?? "",
          srcPresent: image.hasAttribute("src"),
          srcSetPresent: image.hasAttribute("srcset"),
          complete: image.complete,
          naturalWidthPositive: image.naturalWidth > 0,
          loading: image.loading === "lazy" || image.loading === "eager" ? image.loading : "unknown" as const,
          viewportState,
          scrollAttempted: state?.scrolledSources.get(image) === `${image.getAttribute("src") ?? ""}\0${image.getAttribute("srcset") ?? ""}\0${image.currentSrc}`,
        };
      });
    }, {
      maxValueChars: MAX_IMAGE_SOURCE_VALUE_CHARS,
      maxHistoryEntries: MAX_IMAGE_SOURCE_HISTORY,
      maxHistoryBytes: MAX_IMAGE_SOURCE_HISTORY_BYTES,
    });
    const signature = snapshot.map((image) => (
      `${image.id}\0${image.source}\0${image.sourceSet}\0${image.currentSrc}\0${image.loaded}`
    )).join("\n");
    const allLoaded = snapshot.length > 0 && snapshot.every((image) => (
      Boolean(image.currentSrc) && image.loaded
    ));
    if (allLoaded && signature === previousSignature) {
      stablePasses += 1;
      if (stablePasses >= 2) {
        removeRequestListeners();
        const images = await captureImages();
        return {
          images,
          complete: true,
          scrollAttempts,
          observationCoverage: coverage,
        };
      }
    } else {
      stablePasses = 0;
    }
    previousSignature = signature;
    await page.waitForTimeout(50);
  }

  removeRequestListeners();
  const images = await captureImages();
  return {
    images,
    complete: false,
    scrollAttempts,
    observationCoverage: coverage,
  };
}

export async function assertPublicProfileShell(
  page: Page,
  path: string,
  heading: string,
): Promise<void> {
  const response = await page.goto(path, { waitUntil: "domcontentloaded" });
  expect(response?.status()).toBe(200);

  // RootLayout's client-only insertion effect adds this app-owned marker after
  // hydration starts; it is absent from the server-rendered HTML.
  await expect(page.locator("next-route-announcer")).toHaveCount(1);
  await expect(page.getByRole("banner")).toBeVisible();
  await expect(page.getByRole("heading", { name: heading, exact: true }).first()).toBeVisible();
  await expectPlatformBodyFont(page);

  await page.evaluate(async () => {
    const snapshot = () => {
      const root = document.documentElement;
      const bounds = (element: Element | null) => {
        if (!element) return null;
        const rect = element.getBoundingClientRect();
        return [rect.x, rect.y, rect.width, rect.height];
      };
      return JSON.stringify({
        viewportWidth: root.clientWidth,
        scrollWidth: root.scrollWidth,
        scrollHeight: root.scrollHeight,
        body: bounds(document.body),
        profile: bounds(document.querySelector(".public-profile-view")),
      });
    };

    let previous = "";
    let stableFrames = 0;
    for (let frame = 0; frame < 8; frame += 1) {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      const current = snapshot();
      stableFrames = current === previous ? stableFrames + 1 : 0;
      if (stableFrames >= 2) return;
      previous = current;
    }
    throw new Error("public profile layout did not stabilize within 8 animation frames");
  });

  await expectNoHorizontalOverflow(page);
}

export async function expectPlatformBodyFont(page: Page): Promise<void> {
  await expect(page.locator("body")).toHaveCSS("font-family", /serif|system|Arial|Inter/i);
}

export async function expectNoHorizontalOverflow(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => Math.max(
    0,
    document.documentElement.scrollWidth - document.documentElement.clientWidth,
  ));
  expect(overflow).toBeLessThanOrEqual(2);
}
