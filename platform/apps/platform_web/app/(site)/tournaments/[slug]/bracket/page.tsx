import type { Metadata } from "next";
import { notFound, redirect } from "next/navigation";
import { cookies } from "next/headers";
import { ArrowLeft } from "lucide-react";
import { BracketBoard } from "@/components/bracket/bracket-board";
import { Hero } from "@/components/layout/hero";
import { HistoryBackLink } from "@/components/layout/history-back-link";
import { normalizeTournamentInviteCode, PlatformApiError } from "@/lib/platform-api";
import { getServerTournamentWorkspace } from "@/lib/server-tournament-workspace";

export const metadata: Metadata = {
  title: "Сетка турнира"
};

export default async function TournamentBracketPage({
  params,
  searchParams
}: {
  params: Promise<{ slug: string }>;
  searchParams?: Promise<{ invite_code?: string | string[] }>;
}) {
  const { slug } = await params;
  const resolvedSearchParams = await searchParams;
  const inviteCode = normalizeTournamentInviteCode(resolvedSearchParams?.invite_code);
  const cookieHeader = (await cookies()).toString();
  const requestHeaders: HeadersInit = cookieHeader ? { cookie: cookieHeader } : {};

  let workspace: Awaited<ReturnType<typeof getServerTournamentWorkspace>>;
  try {
    workspace = await getServerTournamentWorkspace(slug, requestHeaders, {
      participantsLimit: 0,
      workspaceView: "bracket_board",
      includeCurrentUser: false,
      inviteCode
    });
  } catch (error) {
    if (error instanceof PlatformApiError && (error.status === 401 || error.status === 403)) {
      redirect(`/tournaments/${encodeURIComponent(slug)}${inviteCode ? `?invite_code=${encodeURIComponent(inviteCode)}` : ""}`);
    }
    throw error;
  }

  if (!workspace) {
    notFound();
  }
  const { tournament } = workspace;

  return (
    <>
      <div className="page-noise" aria-hidden="true" />
      <Hero title={tournament.title} subtitle="Следите за командами и результатами по ходу турнира." />
      <main className="main">
        <HistoryBackLink className="outline-button tournament-profile-back" fallbackHref={`/tournaments/${encodeURIComponent(slug)}`}>
          <ArrowLeft aria-hidden="true" size={18} />
          Назад к турниру
        </HistoryBackLink>
        <BracketBoard initialBracket={tournament.bracket} inviteCode={inviteCode} slug={slug} />
      </main>
    </>
  );
}
