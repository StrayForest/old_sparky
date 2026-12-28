import { getTournamentSummaries } from "@/lib/platform-api";
import type { TournamentPage } from "@/lib/types";

// Only the anonymous, unfiltered Russian first page. Next's per-render
// background revalidation would outlive a shared fetch promise on a stale hit.
const freshMs = 15_000;
let cached: { page: TournamentPage; expiresAt: number } | undefined;
let pending: Promise<TournamentPage> | undefined;

export function getInitialPublicCatalog(): Promise<TournamentPage> {
  if (typeof window !== "undefined") {
    throw new Error("The shared public catalog is server-only.");
  }
  if (cached && Date.now() < cached.expiresAt) {
    return Promise.resolve(cached.page);
  }
  if (!pending) {
    cached = undefined;
    pending = getTournamentSummaries({ limit: 9 }, { signal: AbortSignal.timeout(5_000) })
      .then((page) => {
        cached = { page, expiresAt: Date.now() + freshMs };
        return page;
      })
      .finally(() => {
        pending = undefined;
      });
  }
  return pending;
}
