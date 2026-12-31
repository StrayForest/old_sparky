import { memo, useEffect, useState, type ReactNode } from "react";
import { CirclePlay, Clock, Users } from "lucide-react";
import { CspImage } from "@/components/media/csp-image";
import { PreparedMedia } from "@/components/media/prepared-media";
import { deadlockRankIconPath, deadlockRankPlaceholderPath } from "@/lib/deadlock";
import { translate as t } from "@/lib/i18n";
import type { PlatformMediaDescriptor } from "@/lib/platform-types";
import { tournamentCoverAssetUrl } from "@/lib/tournament-covers";
import { tournamentDateLabels } from "@/lib/tournament-dates";
import { ranks } from "@/lib/tournament-model";
import "./create-tournament-ticket.css";

type TicketProps = {
  title: string;
  owner: string;
  avatarUrl: string | null;
  avatarMedia: PlatformMediaDescriptor | null;
  coverUrl: string;
  rankCodes: string[];
  serverNowMs: number;
  startsAt: string;
  registrationEnds: string;
  endsOn: string;
  teams: number;
  participants: number | null;
};

export const CreateTournamentTicket = memo(function CreateTournamentTicket({
  title, owner, avatarUrl, avatarMedia, coverUrl, rankCodes,
  serverNowMs, startsAt, registrationEnds, endsOn, teams, participants
}: TicketProps) {
  return <TournamentTicket preview title={title} owner={owner} avatarUrl={avatarUrl} avatarMedia={avatarMedia}
    coverUrl={coverUrl} rankCodes={rankCodes} teams={teams} participants={participants}
    {...tournamentDateLabels(startsAt, endsOn)}
    timers={<TicketTimers serverNowMs={serverNowMs} registrationEnds={registrationEnds} startsAt={startsAt} />} />;
});

type TournamentTicketProps = Omit<TicketProps, "startsAt" | "registrationEnds" | "endsOn" | "serverNowMs"> & {
  preview?: boolean;
  coverMedia?: PlatformMediaDescriptor | null;
  startsAtLabel: string;
  startTimeLabel: string;
  registered?: number;
  formed?: boolean;
  timers: ReactNode;
};

export function TournamentTicket({
  title, owner, avatarUrl, avatarMedia, coverUrl, coverMedia, rankCodes,
  startsAtLabel, startTimeLabel, teams, participants, timers, registered = 0, formed = false, preview = false
}: TournamentTicketProps) {
  const Heading = preview ? "h3" : "h2";
  const unlimitedTeams = preview && teams === 8192;
  return (
    <div className="tk-preview">
      <article className="tk-card" data-testid={preview ? "tournament-card" : undefined} aria-label={preview ? t("organizer.previewCard") : undefined}>
        <div className="tk-cover cover-box">
          {preview ? <CspImage className="cover-preview-image" alt="" fill loading="eager" src={tournamentCoverAssetUrl(coverUrl)} />
            : <PreparedMedia alt="" className="card-banner-media" descriptor={coverMedia}
                fallbackUrl={tournamentCoverAssetUrl(coverUrl)} sizes="(max-width: 700px) 100vw, 520px" />}
          <Heading className="tk-name">{title || t("create.title")}</Heading>
          <div className={startsAtLabel.includes(" – ") ? "tk-when range" : "tk-when"}>
            <span className="tk-date">{startsAtLabel}</span>
            {startTimeLabel && <><i aria-hidden="true" /><span className="tk-start">{startTimeLabel}</span></>}
          </div>
        </div>
        <div className="tk-inner">
          <div className="tk-ticket">
            <div className="tk-owner">
              <span className="tk-avatar" aria-hidden="true">
                <svg className="tk-seal" width="48" height="48" viewBox="0 0 48 48" fill="none" stroke="currentColor">
                  <path strokeWidth=".9" d="M47.4 24 45.32 26.81 46.6 30.06 43.86 32.23 44.26 35.7 41.06 37.09 40.55 40.55 37.09 41.06 35.7 44.26 32.23 43.86 30.06 46.6 26.81 45.32 24 47.4 21.19 45.32 17.94 46.6 15.77 43.86 12.3 44.26 10.91 41.06 7.45 40.55 6.94 37.09 3.74 35.7 4.14 32.23 1.4 30.06 2.68 26.81 .6 24 2.68 21.19 1.4 17.94 4.14 15.77 3.74 12.3 6.94 10.91 7.45 7.45 10.91 6.94 12.3 3.74 15.77 4.14 17.94 1.4 21.19 2.68 24 .6 26.81 2.68 30.06 1.4 32.23 4.14 35.7 3.74 37.09 6.94 40.55 7.45 41.06 10.91 44.26 12.3 43.86 15.77 46.6 17.94 45.32 21.19Z" />
                  <circle cx="24" cy="24" r="20" strokeWidth=".65" />
                </svg>
                <span className="tk-face">
                  {Array.from(owner)[0]?.toUpperCase()}
                  <PreparedMedia alt="" descriptor={avatarMedia} fallbackUrl={avatarUrl} sizes="35px" width={35} height={35} />
                </span>
              </span>
              <div><span className="tk-lbl">{t("common.organizer")}</span><b className="tk-handle" title={owner}>{owner}</b></div>
            </div>
            {timers}
          </div>
          <div>
            <div className="tk-rt"><Flourish />{t("organizer.allowedRanks")}<Flourish /></div>
            <div className={rankCodes.length === ranks.length ? "tk-badges" : "tk-badges subset"}>
              {!rankCodes.length && <span className="tk-empty">{t("create.emptyRanks")}</span>}
              {ranks.filter((rank) => rankCodes.includes(rank.code)).map(({ code, label }) => (
                <CspImage key={code} alt={label} title={label} className="tk-gem" loading={preview ? "eager" : "lazy"} width={36} height={32}
                  src={deadlockRankIconPath(code)} onError={(event) => {
                    if (event.currentTarget.getAttribute("src") !== deadlockRankPlaceholderPath) {
                      event.currentTarget.src = deadlockRankPlaceholderPath;
                    }
                  }} />
              ))}
            </div>
          </div>
        </div>
        <div className="tk-tear" aria-hidden="true" />
        <div className="tk-inner tk-stub">
          <div className="tk-totals">
            <div className="tk-teams">
              <span className="tk-lbl">{t(formed ? "tournament.teamsFormed" : "tournament.teamLimit")}</span>
              <b data-testid="team-limit-value" className={unlimitedTeams ? "no-cap" : undefined}>
                <Users aria-hidden="true" size={16} />{unlimitedTeams ? t("create.noLimit") : teams}
              </b>
            </div>
            <div className="tk-registration" data-testid={!preview && participants == null ? "participant-limit-unlimited" : undefined}>
              <div className="tk-regText"><span className="tk-lbl">{t("create.registered")}</span>
                <b>{registered} <em>/</em> {preview ? participants?.toLocaleString("ru-RU") ?? "∞" : participants ?? "∞"}</b>
              </div>
              <progress aria-label={t("create.capacity")} value={participants ? registered : 0} max={participants ?? 999_999_999} />
            </div>
          </div>
        </div>
      </article>
    </div>
  );
}

function Flourish() {
  return (
    <i aria-hidden="true">
      <svg width="20" height="12" viewBox="0 0 20 12" fill="currentColor">
        <path d="M0 6 3.2 4.2 6.4 6 3.2 7.8ZM8 6c4.2-.8 4.9-1.6 6-5.8C15 4.4 15.8 5.2 20 6c-4.1.9-5 1.6-6 5.8C12.9 7.6 12.2 6.9 8 6Z" />
      </svg>
    </i>
  );
}

function TicketTimers({ serverNowMs, registrationEnds, startsAt }: Pick<TicketProps, "serverNowMs" | "registrationEnds" | "startsAt">) {
  const [now, setNow] = useState(serverNowMs);
  const [running, setRunning] = useState(true);
  useEffect(() => {
    if (!running) return;
    const tick = () => setNow(Date.now());
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [running]);

  return (
    <div className="tk-timers">
      {[
        { end: registrationEnds, Icon: Clock, label: "create.open", expired: "create.closed" },
        { end: startsAt, Icon: CirclePlay, label: "create.startsIn", expired: "create.started" }
      ].map(({ end, Icon, label, expired }) => {
        const seconds = Math.max(0, Math.ceil((Date.parse(end) - now) / 1000));
        const days = Math.floor(seconds / 86400);
        const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
          .map((value) => String(value).padStart(2, "0")).join(":");
        return (
          <button key={label} type="button" className={days >= 10 ? "tk-timer long-timer" : "tk-timer"}
            title={t(running ? "create.pause" : "create.resume")} aria-pressed={running}
            onClick={() => setRunning((active) => !active)}>
            <Icon aria-hidden="true" size={16} />
            <span>{t(seconds ? label : expired)}</span>
            {seconds > 0 && <b>{days ? t("create.days", { count: days }) : ""}{clock}</b>}
          </button>
        );
      })}
    </div>
  );
}
