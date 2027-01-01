"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { BookText, CalendarDays, ChevronRight, CircleCheck, CircleX, Clock, Eye, Info, Layers, LayoutGrid, ShieldCheck, Trophy, UserRound, Users, Workflow } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useAuth } from "@/components/auth/auth-provider";
import { CopyButton } from "@/components/editor/copy-button";
import { useI18n } from "@/components/i18n-provider";
import { CspImage } from "@/components/media/csp-image";
import { PreparedMedia } from "@/components/media/prepared-media";
import { deadlockRankIconPath } from "@/lib/deadlock";
import { translate as t } from "@/lib/i18n";
import { getOrganizerInvite } from "@/lib/platform-api";
import { isActiveParticipantStatus, participantLimit, ranks } from "@/lib/tournament-model";
import type { Registration, TournamentDetail } from "@/lib/types";
import { useTournamentRegistration } from "./tournament-registration-actions";
import { currentStage, formatRule, stageDate, TournamentStages } from "./tournament-stages";
import styles from "./tournament-workspace.module.css";

// Hydrate the board with its parent. A nested loading boundary lets the
// parent's rail ref update replace a still-streaming server board.
const Board = dynamic(() => import("@/components/bracket/bracket-board").then((module) => module.BracketBoard));

const tabs = ["overview", "teams", "bracket", "rules"] as const;
const icons = [LayoutGrid, Users, Workflow, BookText];
type Tab = typeof tabs[number];
type Target = { teamId?: string; matchId?: string; focusId?: string };

const plural = new Intl.PluralRules("ru-RU");
const format = new Intl.NumberFormat("ru-RU", { useGrouping: true });

function roundSummary(detail: TournamentDetail) {
  if (detail.status === "completed") return t("cup.complete");
  if (detail.status === "cancelled") return t("cup.cancelled");
  const { matches } = detail.bracket;
  const active = matches.find((match) => match.status === "live")
    ?? matches.find((match) => match.status !== "completed" && match.ready) ?? matches[0];
  if (!active) {
    const count = Math.ceil(Math.log2(detail.formedTeamsCount || detail.teamsCount || 2));
    return count + " " + t("cup.round." + plural.select(count));
  }
  const last = matches.reduce((max, match) => Math.max(max, match.roundNumber), 0);
  const final = matches.filter((match) => match.roundNumber === last).length === 1;
  const labels = [t("cup.final"), t("bracket.semi"), t("bracket.quarter")];
  return (final && labels[last - active.roundNumber]) || t("bracket.round", { round: active.roundNumber });
}

function InviteCode({ code }: { code: string }) {
  return <CopyButton showCode value={code} className="tournament-invite-code"
    testId="tournament-detail-invite-code" label={t("tournament.copyInvite")} copiedLabel={t("tournament.inviteCopied")} />;
}

function OrganizerInvite({ slug, id }: { slug: string; id: string }) {
  const [attempt, setAttempt] = useState(0);
  const [code, setCode] = useState<string | null>();
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    function refresh() {
      setCode(undefined);
      setAttempt((value) => value + 1);
    }
    void getOrganizerInvite(slug, id, controller.signal).then((invite) => {
      if (controller.signal.aborted) return;
      setCode(invite?.code ?? null);
      window.addEventListener("focus", refresh);
      if (invite?.expiresAt) {
        const expiry = Date.parse(invite.expiresAt);
        function checkExpiry() {
          const remaining = expiry - Date.now();
          if (remaining <= 0) refresh();
          else timer = window.setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
        }
        checkExpiry();
      }
    }).catch(() => { if (!controller.signal.aborted) setCode("failed"); });
    return () => {
      controller.abort();
      window.removeEventListener("focus", refresh);
      window.clearTimeout(timer);
    };
  }, [slug, id, attempt]);
  if (code === "failed") return <small role="alert">{t("tournament.inviteLoadFailed")}{" "}
    <button type="button" onClick={() => { setCode(undefined); setAttempt(attempt + 1); }}>{t("common.retry")}</button>
  </small>;
  if (code === null) return <small role="status">{t("tournament.noActiveInvite")}</small>;
  return code ? <InviteCode code={code} /> : null;
}

function Overview({ detail, actorUserId }: { detail: TournamentDetail; actorUserId: string | null }) {
  const available = ranks.filter((rank) => !detail.allowedRanks.length || detail.allowedRanks.includes(rank.code)).reverse();
  const teamsLabel = detail.formedTeamsCount ? "cup.teams" : "tournament.teamLimit";
  const facts = [
    { icon: ShieldCheck, label: teamsLabel, value: format.format(detail.formedTeamsCount || detail.teamsCount) },
    { icon: null, label: "cup.early", value: detail.matchFormat.toUpperCase() },
    { icon: null, label: "bracket.semi", value: detail.semifinalFormat.toUpperCase() },
    { icon: Trophy, label: "cup.final", value: detail.finalFormat.toUpperCase() }
  ];
  return (
    <section className={styles.about}>
      <div>
        <div className={styles.aboutTitle}>
          <h2>{t("cup.about")}</h2>
          {detail.inviteCode ? <InviteCode code={detail.inviteCode} />
            : actorUserId && actorUserId === detail.organizerUserId
              ? <OrganizerInvite key={`${detail.id}:${actorUserId}`} slug={detail.slug} id={detail.id} /> : null}
        </div>
        {detail.description ? <p className="tournament-description-text">{detail.description}</p> : null}
      </div>
      <dl className={styles.facts}>
        {facts.map(({ icon: Icon, label, value }) => (
          <div key={label}>
            <dt>{Icon && <Icon size={20} aria-hidden="true" />}{t(label)}</dt>
            <dd data-testid={label === teamsLabel ? "team-limit-value" : undefined}>{value}</dd>
          </div>
        ))}
      </dl>
      <div className={styles.ranks}>
        <div><h3>{t("cup.ranks")}</h3>
          <span>{available.length > 1 ? available[0].label + " — " + available[available.length - 1].label : available[0]?.label}</span>
        </div>
        <div>{available.map((rank) => (
          <CspImage key={rank.code} src={deadlockRankIconPath(rank.code)} alt={rank.label} title={rank.label} height={40} width={40} />
        ))}</div>
      </div>
    </section>
  );
}

function Rules({ detail }: { detail: TournamentDetail }) {
  const allowed = ranks.filter((rank) => detail.allowedRanks.includes(rank.code)).reverse();
  const rules = [
    ["cup.registrationRule", t("cup.registrationInfo") + (allowed.length ? " " + t("cup.ranks") + " — " + allowed.map(({ label }) => label).join(", ") + "." : "")],
    ["cup.confirmRule", stageDate(detail.schedule?.checkInStartsAt, false, detail.schedule?.checkInEndsAt) + ". " + t("cup.confirmInfo")],
    ["cup.teamRule", t("cup.teamInfo") + " " + stageDate(detail.startsAtIso)],
    ["cup.formatRule", formatRule(detail)]
  ];
  return (
    <section className={styles.rules}>
      <h2>{t("cup.rulesTitle")}</h2>
      {rules.map(([name, text], index) => (
        <div key={name}>
          <span aria-hidden="true">{String(index + 1).padStart(2, "0")}</span>
          <div><h3>{t(name)}</h3><p>{text}</p></div>
        </div>
      ))}
    </section>
  );
}

export function TournamentDetailView({ tournament, actorUserId, boardEntry }: {
  tournament: TournamentDetail;
  actorUserId: string | null;
  boardEntry: boolean;
}) {
  const { t } = useI18n();
  const router = useRouter();
  const { user } = useAuth();
  const params = useSearchParams();
  const [detail, setDetail] = useState(tournament);
  const [loadedAt] = useState(() => performance.now());
  const [rail, setRail] = useState<HTMLDivElement | null>(null);
  const [vertical, setVertical] = useState(true);
  useEffect(() => {
    const wide = window.matchMedia("(min-width:1080px)");
    const update = () => setVertical(wide.matches);
    update();
    wide.addEventListener("change", update);
    return () => wide.removeEventListener("change", update);
  }, []);
  const state = useTournamentRegistration({
    tournament: detail,
    actorUserId,
    onRegistrationChange: (registration, previous) => {
      setDetail((current) => updateCurrentUserRegistration(current, actorUserId, registration, previous,
        user?.id === actorUserId ? user?.avatar_url ?? null : null));
    }
  });
  const projectedTeamId = actorUserId ? detail.currentUserTeamId : null;
  const team = useMemo(() => {
    if (projectedTeamId === null) return undefined;
    if (projectedTeamId !== undefined) return detail.teams.find((item) => item.id === projectedTeamId);
    return detail.teams.find((item) => item.members.some((member) => member.userId === actorUserId));
  }, [actorUserId, detail.teams, projectedTeamId]);
  const reserve = detail.currentUserIsSubstitute ?? team?.members.find((member) => member.userId === actorUserId)?.isSubstitute;
  const personal = team ? t(reserve ? "cup.reserve" : "cup.starter")
    : t(state.inactiveParticipant ? "tournament.stepInactiveParticipantAction"
      : !state.registered ? "cup.noEntry" : state.teamsFormed ? "tournament.notAssignedTitle"
      : state.checkedIn ? "cup.distributing" : "cup.noVote");
  const PersonalIcon = team ? (reserve ? Layers : CircleCheck)
    : !state.registered ? Eye : state.checkedIn && !state.teamsFormed ? Clock : CircleX;
  const personalLabel = team ? personal : !state.registered ? t("cup.watching")
    : t(state.checkedIn ? "tournament.stepReadyDoneAction" : "cup.status");
  const current = currentStage(detail, state);
  const conflict = actorUserId && !state.teamsFormed && !state.inactiveParticipant
    && (detail.status === "registration_open" || (state.registered && detail.status === "registration_closed"))
    && detail.activeCommitment?.tournamentId !== detail.id
    ? detail.activeCommitment : null;
  const status = detail.status === "cancelled" ? "cup.cancelled" : detail.status === "completed" ? "cup.complete"
    : ["cup.open", "cup.confirmation", "cup.distributing", "cup.matches"][current];
  const limit = participantLimit(detail);
  const portraits = detail.registrationPreview?.slice(0, 5) ?? [];
  const count = detail.formedTeamsCount;
  const summaries = [
    t("cup.conditions"),
    count ? format.format(count) + " " + t("cup.team." + plural.select(count)) : t("cup.players"),
    roundSummary(detail),
    t("cup.order")
  ];
  const tab: Tab = params.get("tab") === "teams" ? "teams" : boardEntry ? "bracket"
    : params.get("tab") === "rules" ? "rules" : "overview";
  const path = "/tournaments/" + encodeURIComponent(detail.slug);
  function href(next: Tab, target: Target = {}) {
    const query = new URLSearchParams();
    if (detail.inviteCode) query.set("invite_code", detail.inviteCode);
    if (next === "teams" || next === "rules") query.set("tab", next);
    if (target.teamId) query.set("team", target.teamId);
    if (target.matchId) query.set("match", target.matchId);
    if (target.focusId) query.set("focus", target.focusId);
    return path + (next === "bracket" || (next === "teams" && boardEntry) ? "/bracket" : "")
      + (query.size ? "?" + query.toString() : "");
  }
  function navigate(next: Tab, target?: Target) {
    const url = href(next, target);
    if (url.split("?")[0] === window.location.pathname) {
      window.history.pushState(null, "", url);
    } else {
      router.push(url, { scroll: false });
    }
  }
  const goTeam = () => navigate("teams", { teamId: team?.id });
  return (
    <div className={styles.workspace}>
      <div className={styles.banner}>
        <div className={styles.heading}>
          <div>
            <div className={styles.status}>{t(status)}</div>
            <h1>{detail.title}</h1>
            <div className={styles.meta}>
              <span data-testid="cup-date">
                <CalendarDays size={16} aria-hidden="true" />
                {detail.startsAtLabel.includes(" – ") ? detail.startsAtLabel + " · " + detail.startTimeLabel : stageDate(detail.startsAtIso)}
              </span>
              <span>
                {detail.organizerAvatarMedia || detail.organizerAvatarUrl ? (
                  <PreparedMedia alt="" descriptor={detail.organizerAvatarMedia} fallbackUrl={detail.organizerAvatarUrl}
                    sizes="26px" width={26} height={26} />
                ) : null}
                {detail.organizerName}
              </span>
            </div>
          </div>
          <div className={styles.entry}>
            <div className={styles.enrolled}>
              {portraits.length ? (
                <div className={styles.portraits} aria-hidden="true" data-testid="registered-avatars">
                  {portraits.map((player) => player.avatarUrl
                    ? <CspImage key={player.userId} alt="" width={37} height={37} src={player.avatarUrl} />
                    : <UserRound key={player.userId} size={37} />)}
                  {limit.current > 5 && <span>…</span>}
                </div>
              ) : null}
              <div><small>{t("cup.enrolled")}</small>
                <b className="participants-value">{format.format(limit.current)}{limit.kind === "limited" ? <em> / {format.format(limit.max)}</em> : null}</b>
              </div>
            </div>
            {current >= 2 && detail.status !== "cancelled" ? (
              <button type="button" className={styles.personal} data-state={!team ? "observer" : reserve ? "reserve" : "starter"} onClick={team ? goTeam : () => navigate("overview")}>
                <PersonalIcon size={22} aria-hidden="true" />
                <span><small>{personalLabel}</small>
                  <b>{team ? <>{team.name} <ChevronRight size={16} aria-hidden="true" /></> : personal}</b>
                </span>
              </button>
            ) : null}
          </div>
        </div>
      </div>
      <div className={styles.content}>
        <div className={styles.rail}>
          <nav role="tablist" className={styles.tabs} aria-label={t("cup.sections")} aria-orientation={vertical ? "vertical" : "horizontal"}>
            {tabs.map((name, index) => {
              const Icon = icons[index];
              return (
                <Link id={"cup-" + name} key={name} href={href(name)} prefetch={false} scroll={false} role="tab"
                  aria-selected={tab === name} aria-controls="cup-panel" aria-label={t("cup." + name)} tabIndex={name === tab ? 0 : -1}
                  onClick={(event) => {
                    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
                    event.preventDefault();
                    navigate(name);
                  }}
                  onKeyDown={(event) => {
                    const key = event.key;
                    const destination = key === "Home" ? 0 : key === "End" ? 3
                      : key === (vertical ? "ArrowDown" : "ArrowRight") ? (index + 1) % 4
                        : key === (vertical ? "ArrowUp" : "ArrowLeft") ? (index + 3) % 4
                          : key === " " ? index : null;
                    if (destination === null) return;
                    event.preventDefault();
                    document.getElementById("cup-" + tabs[destination])?.focus();
                    navigate(tabs[destination]);
                  }}>
                  <Icon aria-hidden="true" size={20} /><span>{t("cup." + name)}<small>{summaries[index]}</small></span>
                </Link>
              );
            })}
          </nav>
          <div ref={setRail} />
        </div>
        <div id="cup-panel" role="tabpanel" aria-labelledby={"cup-" + tab} className={styles.panel}>
          {tab === "overview" ? (
            <>
              {conflict ? (
                <aside className="panel tournament-conflict" data-testid="tournament-commitment-blocked">
                  <Info size={20} aria-hidden="true" />
                  <div>
                    <strong>{t("tournament.commitmentTitle")}</strong>
                    <p>{t("tournament.commitmentWarning", { team: conflict.teamName, tournament: conflict.tournamentName })}</p>
                  </div>
                </aside>
              ) : null}
              <TournamentStages detail={detail} current={current} state={state} personal={personal} team={team} loadedAt={loadedAt}
                StatusIcon={PersonalIcon} onTeam={goTeam} onBoard={() => navigate("bracket", { teamId: team?.id })} />
              <Overview detail={detail} actorUserId={actorUserId} />
            </>
          ) : tab === "rules" ? <Rules detail={detail} /> : (
            <Board slug={detail.slug} initialBracket={detail.bracket} inviteCode={detail.inviteCode ?? undefined}
              view={tab} teams={detail.teams} actorUserId={actorUserId} rail={rail} onViewChange={navigate}
              ownTeamId={team?.id ?? projectedTeamId} teamId={params.get("team") ?? undefined}
              matchId={params.get("match") ?? undefined} focusId={params.get("focus") ?? undefined}
              onBracketChange={(bracket) => setDetail((previous) => ({
                ...previous, bracket, teams: bracket.teams, status: bracket.tournamentStatus
              }))} />
          )}
        </div>
      </div>
    </div>
  );
}

function updateCurrentUserRegistration(
  tournament: TournamentDetail,
  actorUserId: string | null,
  registration: Registration | null,
  previous: Registration | null,
  avatarUrl: string | null
): TournamentDetail {
  if (!actorUserId) {
    return tournament;
  }

  const wasRegistered = Boolean(
    isActiveParticipantStatus(tournament.currentUserParticipantStatus)
    || tournament.registrations.some(
      (item) => item.userId === actorUserId && isActiveParticipantStatus(item.status)
    )
    || (previous && isActiveParticipantStatus(previous.status))
  );
  const isRegistered = Boolean(registration && isActiveParticipantStatus(registration.status));

  const registrations = registration
    ? upsertRegistration(tournament.registrations, registration)
    : tournament.registrations.filter(
        (item) => item.id !== previous?.id && item.userId !== actorUserId
      );
  const participantCount = Math.max(
    0,
    tournament.participantCount + (isRegistered && !wasRegistered ? 1 : 0) - (!isRegistered && wasRegistered ? 1 : 0)
  );

  // The sixth preview row fills a vacancy immediately, without requesting a participant page.
  const preview = tournament.registrationPreview ?? [];
  const registrationPreview = !isRegistered ? preview.filter((player) => player.userId !== actorUserId)
    : wasRegistered || tournament.participantCount >= 6 ? preview : [...preview, { userId: actorUserId, avatarUrl }];
  return {
    ...tournament,
    registrations,
    registrationPreview,
    participantCount,
    currentUserParticipantStatus: registration?.status ?? null
  };
}

function upsertRegistration(registrations: Registration[], registration: Registration): Registration[] {
  const existingIndex = registrations.findIndex(
    (item) => item.id === registration.id || item.userId === registration.userId
  );
  if (existingIndex === -1) {
    return [...registrations, registration];
  }
  return registrations.map((item, index) => index === existingIndex ? registration : item);
}
