import Link from "next/link";
import { CirclePlay, Clock } from "lucide-react";
import { translate as t } from "@/lib/i18n";
import { participantLimit, ranks } from "@/lib/tournament-model";
import type { TournamentSummary } from "@/lib/types";
import { TournamentTicket } from "./create-tournament-ticket";
import { TournamentCountdownLabel } from "./tournament-countdown-label";

export function TournamentCard({ tournament }: { tournament: TournamentSummary }) {
  const limit = participantLimit(tournament);
  return (
    <Link className="catalog-ticket" data-testid="tournament-card"
      aria-label={t("tournaments.openTournament") + ": " + tournament.title}
      href={`/tournaments/${tournament.slug}`}>
      <TournamentTicket title={tournament.title} owner={tournament.organizerName}
        avatarUrl={tournament.organizerAvatarUrl ?? null} avatarMedia={tournament.organizerAvatarMedia ?? null}
        coverUrl={tournament.coverUrl ?? ""} coverMedia={tournament.coverMedia}
        rankCodes={tournament.allowedRanks.length ? tournament.allowedRanks : ranks.map((rank) => rank.code)}
        startsAtLabel={tournament.startsAtLabel} startTimeLabel={tournament.startTimeLabel}
        teams={tournament.formedTeamsCount ?? tournament.teamsCount} formed={Boolean(tournament.formedTeamsCount)}
        participants={limit.kind === "limited" ? limit.max : null} registered={limit.current}
        timers={
          <div className="tk-timers">
            <div className="tk-timer">
              <Clock size={16} aria-hidden="true" />
              <TournamentCountdownLabel targetIso={tournament.registrationClosesAtIso}
                fallbackLabel={tournament.registrationTimerLabel} prefix={t("create.open")} elapsedLabel={t("create.closed")} />
            </div>
            <div className="tk-timer">
              <CirclePlay size={16} aria-hidden="true" />
              <TournamentCountdownLabel targetIso={tournament.startsAtIso}
                fallbackLabel={tournament.startTimerLabel} prefix={t("create.startsIn")} elapsedLabel={t("tournament.started")} />
            </div>
          </div>
        }
      />
    </Link>
  );
}
