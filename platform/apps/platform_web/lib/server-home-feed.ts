import { formatPatchDate, formatPatchTitle, isNewPatch } from "@/lib/patch-format";
import { getPublicHomeContent } from "@/lib/platform-api";
import type { PlatformHomeContent } from "@/lib/platform-types";

const freshMs = 300_000;
const videoDateFormatter = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric",
  month: "long",
  year: "numeric"
});

function projectFeed({ patches, videos }: PlatformHomeContent) {
  return {
    featuredPublishedAt: patches[0]?.published_at,
    patches: patches.slice(0, 4).map(({ id, title, published_at }) => ({
      id,
      title: formatPatchTitle(title),
      date: formatPatchDate(published_at)
    })),
    videos: videos.slice(0, 4).map(({ id, title, url, thumbnail_url, published_at }) => ({
      id,
      title,
      url,
      thumbnail_url,
      date: videoDateFormatter.format(new Date(published_at))
    }))
  };
}

type Snapshot = ReturnType<typeof projectFeed>;

// The three-day badge can expire while the cards are still fresh.
function displayFeed({ featuredPublishedAt, patches, videos }: Snapshot) {
  return { patches, videos, featuredNew: !!featuredPublishedAt && isNewPatch(featuredPublishedAt) };
}

export type HomeFeed = ReturnType<typeof displayFeed>;
let cached: { snapshot: Snapshot; expiresAt: number } | undefined;
let pending: Promise<HomeFeed | null> | undefined;

export function getHomeFeed(): HomeFeed | Promise<HomeFeed | null> {
  if (typeof window !== "undefined") {
    throw new Error("The shared home feed is server-only.");
  }
  if (cached && Date.now() < cached.expiresAt) {
    return displayFeed(cached.snapshot);
  }
  if (!pending) {
    cached = undefined;
    pending = getPublicHomeContent()
      .then((content) => {
        const snapshot = projectFeed(content);
        cached = { snapshot, expiresAt: Date.now() + freshMs };
        return displayFeed(snapshot);
      })
      .catch(() => null)
      .finally(() => {
        pending = undefined;
      });
  }
  return pending;
}
