"use client";

import dynamic from "next/dynamic";
import { RouteLoadingPanel } from "@/components/layout/loading-shells";
import type { TournamentDetail } from "@/lib/types";

type TournamentDetailViewBoundaryProps = {
  tournament: TournamentDetail;
  boardEntry: boolean;
  actorUserId: string | null;
};

const ClientTournamentDetailView = dynamic(
  () => import("@/components/tournaments/tournament-detail-view").then((module) => module.TournamentDetailView),
  {
    ssr: false,
    loading: () => <RouteLoadingPanel />
  }
);

const BoardTournamentDetailView = dynamic(
  () => import("@/components/tournaments/tournament-detail-view").then((module) => module.TournamentDetailView)
);

export function TournamentDetailViewBoundary(props: TournamentDetailViewBoundaryProps) {
  if (props.boardEntry) return <BoardTournamentDetailView {...props} />;
  return <ClientTournamentDetailView {...props} />;
}
