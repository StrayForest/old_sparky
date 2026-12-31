import type { Metadata } from "next";
import { notFound, redirect } from "next/navigation";
import { cookies } from "next/headers";
import { TournamentDetailClientPage } from "@/components/tournaments/tournament-detail-client-page";
import { translate } from "@/lib/i18n";
import { normalizeTournamentInviteCode, PlatformApiError } from "@/lib/platform-api";
import { getServerTournamentWorkspace } from "@/lib/server-tournament-workspace";

export const metadata: Metadata = {
  title: translate("cup.bracketTitle")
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
  return (
    <TournamentDetailClientPage
      slug={slug}
      inviteCode={inviteCode}
      initialTournament={workspace.tournament}
      boardEntry
    />
  );
}
