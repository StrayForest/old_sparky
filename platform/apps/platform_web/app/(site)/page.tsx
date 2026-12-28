import type { Metadata } from "next";
import { Suspense } from "react";
import { HomeFeedSections, HomePageContent } from "@/components/home/home-page-content";
import { getHomeFeed, type HomeFeed } from "@/lib/server-home-feed";

export const metadata: Metadata = {
  title: "Главная",
  description: "Турниры, обновления Deadlock, Драфты и новые видео Old Sparky."
};

export default function HomePage() {
  const feed = getHomeFeed();
  return (
    <HomePageContent>
      {feed instanceof Promise ? (
        <Suspense fallback={<HomeFeedSections />}>
          <PendingFeed feed={feed} />
        </Suspense>
      ) : <HomeFeedSections content={feed} />}
    </HomePageContent>
  );
}

async function PendingFeed({ feed }: { feed: Promise<HomeFeed | null> }) {
  return <HomeFeedSections content={await feed} />;
}
