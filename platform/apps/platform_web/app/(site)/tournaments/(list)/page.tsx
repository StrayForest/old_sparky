import type { Metadata } from "next";
import { Hero } from "@/components/layout/hero";
import { TournamentListClient } from "@/components/tournaments/tournament-list-client";
import { getInitialPublicCatalog } from "@/lib/server-public-catalog";

export const metadata: Metadata = {
  title: "Турниры",
  description: "Турниры сообщества Old Sparky Arena по Deadlock."
};

export default async function TournamentsPage() {
  const initialPage = await getInitialPublicCatalog();

  return (
    <>
      <div className="page-noise" aria-hidden="true" />
      <Hero
        title="Deadlock-турниры"
        subtitle="Находите турниры, регистрируйтесь и докажите своё превосходство в мире Deadlock."
      />
      <main className="main tournament-catalog">
        <TournamentListClient initialPage={initialPage} />
      </main>
    </>
  );
}
