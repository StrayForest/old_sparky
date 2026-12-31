"use client";

import { Check, Clock, X, type LucideIcon } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useAuth } from "@/components/auth/auth-provider";
import { useI18n } from "@/components/i18n-provider";
import { ProfileCard } from "@/components/profile/editor/player-card";
import { usePlayerCard } from "@/components/profile/editor/use-player-card";
import { prewarmPlatformCsrfToken } from "@/lib/platform-api";
import { translate as t } from "@/lib/i18n";
import type { PlayerProfile, TournamentDetail, Team } from "@/lib/types";
import type { useTournamentRegistration } from "./tournament-registration-actions";
import styles from "./tournament-workspace.module.css";

type RegistrationState = ReturnType<typeof useTournamentRegistration>;

export function stageDate(value?: string | null, compact = false, end?: string) {
  if (!value || !Number.isFinite(Date.parse(value))) return t("cup.noDate");
  const date = new Date(value);
  const zone = { timeZone: "Europe/Moscow" };
  const day = new Intl.DateTimeFormat("ru-RU", {
    ...zone, day: compact ? "2-digit" : "numeric", month: compact ? "2-digit" : "long"
  });
  const time = new Intl.DateTimeFormat("ru-RU", { ...zone, hour: "2-digit", minute: "2-digit" });
  const until = end && Number.isFinite(Date.parse(end)) ? new Date(end) : null;
  const last = until && day.format(until) !== day.format(date) ? day.format(until) + " " : "";
  return day.format(date) + " " + time.format(date)
    + (until ? "–" + last + time.format(until) : "") + " " + t("cup.zone");
}

export function formatRule(detail: TournamentDetail) {
  return t("cup.formatInfo", {
    early: detail.matchFormat.toUpperCase(),
    semi: detail.semifinalFormat.toUpperCase(),
    final: detail.finalFormat.toUpperCase()
  });
}

export function currentStage(detail: TournamentDetail, state: RegistrationState) {
  if (state.teamsFormed || detail.status === "in_progress" || detail.status === "completed") return 3;
  if (detail.status === "registration_open" && (!state.registered || state.readyCheckPhase === "waiting")) return 0;
  if (state.readyCheckPhase === "active" && !state.readyCheckClosed) return 1;
  if (detail.status === "registration_open" && !state.readyCheckClosed) return 0;
  return state.readyCheckClosed ? 2 : 1;
}

function Countdown({ end, opens }: { end: number; opens: boolean }) {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const update = () => setSeconds(Math.max(0, Math.ceil((end - performance.now()) / 1000)));
    update();
    const timer = window.setInterval(update, 1000);
    return () => window.clearInterval(timer);
  }, [end]);
  const clock = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((value) => String(value).padStart(2, "0")).join(":");
  return (
    <div className={styles.countdown}>
      <Clock size={16} aria-hidden="true" />
      {t(opens ? "cup.opens" : "cup.closes")}
      <strong role="timer">{clock}</strong>
    </div>
  );
}

function RegistrationConfirmation({
  detail, leaving, profile, cancel, confirm
}: {
  detail: TournamentDetail;
  leaving: boolean;
  profile?: PlayerProfile | null;
  cancel: () => void;
  confirm: () => void;
}) {
  const panel = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = panel.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  function dismiss() {
    panel.current?.close();
    cancel();
  }
  return (
    <dialog ref={panel} aria-labelledby="registration-title" className={styles.confirm}
      onCancel={(event) => { event.preventDefault(); dismiss(); }}
      onClick={(event) => { if (event.target === event.currentTarget) dismiss(); }}>
      <section>
        <header>
          <h2 id="registration-title">{t(leaving ? "cup.leaveTitle" : "cup.joinTitle")}</h2>
          <button type="button" aria-label={t("common.close")} onClick={dismiss}><X size={20} /></button>
        </header>
        <div><b>{detail.title}</b><span>{stageDate(detail.startsAtIso)}</span></div>
        <div className={styles.player} aria-busy={profile === undefined}>
          {profile ? <ProfileCard profile={profile} /> : profile === null ? <p role="status">{t("bracket.playerUnavailable")}</p> : null}
        </div>
        <p>{leaving ? t("cup.leaveInfo") : t("cup.confirmInfo") + " " + stageDate(detail.schedule?.checkInStartsAt, false, detail.schedule?.checkInEndsAt)}</p>
        <footer>
          <button type="button" onClick={dismiss}>{t("common.back")}</button>
          <button type="button" onClick={() => { panel.current?.close(); confirm(); }} className={styles.primary} disabled={profile === undefined}>
            {t(leaving ? "tournament.stepCancelRegistrationAction" : "cup.joinConfirm")}
          </button>
        </footer>
      </section>
    </dialog>
  );
}

type StageProps = {
  detail: TournamentDetail;
  state: RegistrationState;
  current: number;
  team?: Team;
  personal: string;
  onTeam: () => void;
  onBoard: () => void;
  loadedAt: number;
  StatusIcon: LucideIcon;
};

export function TournamentStages({ detail, current, state, team, personal, onTeam, onBoard, loadedAt, StatusIcon }: StageProps) {
  const { t } = useI18n();
  const { status, user } = useAuth();
  const [selected, setSelected] = useState<number | null>(null);
  const card = usePlayerCard(user?.id ?? null);
  const confirming = Boolean(user && card.selected?.userId === user.id);
  const trigger = useRef<HTMLButtonElement>(null);
  const step = selected ?? current;
  const schedule = detail.schedule;
  const labels = ["cup.register", "cup.ready", "cup.assembly", "cup.start"].map((key) => t(key));
  const dates = (compact: boolean) => [
    schedule ? t("cup.until", { date: stageDate(schedule.registrationClosesAt, compact) }) : t("cup.noDate"),
    stageDate(schedule?.checkInStartsAt, compact, schedule?.checkInEndsAt),
    stageDate(schedule?.teamsFormAt, compact),
    stageDate(schedule?.startsAt ?? detail.startsAtIso, compact)
  ];
  const times = dates(false);
  const short = dates(true);
  const marks = [state.registered, state.checkedIn || Boolean(team),
    state.registered && (state.teamsFormed || (current === 2 && state.checkedIn)), Boolean(team)];
  const canAct = state.registered ? state.canCancelRegistration : state.canRegister;
  const opening = step === 1 && state.readyCheckPhase === "waiting";
  const deadline = step === 0 ? schedule?.registrationClosesAt : opening ? schedule?.checkInStartsAt : schedule?.checkInEndsAt;
  const remaining = Date.parse(deadline ?? "") - Date.parse(detail.serverTime);
  const readOnly = state.readOnlyBearer || state.inactiveParticipant;
  const missed = state.registered && state.readyCheckClosed && !state.checkedIn;
  const caption = t(step === current ? "cup.current" : step < current ? "cup.past" : step === current + 1 ? "cup.next" : "cup.later");
  const matchState = step === 3 && current === 3;
  let title = labels[step];
  let copy = "";
  let actions: ReactNode;
  if (detail.status === "cancelled") {
    title = t("cup.cancelled");
  } else if (step === 0) {
    title = t(state.registered ? "cup.applied" : detail.status === "registration_open" && !state.teamsFormed ? "cup.open" : "tournament.stepRegistrationClosedAction");
    if (readOnly || state.inviteAccessRequired || status !== "authenticated") {
      copy = t(status === "unavailable" ? "auth.sessionUnavailableTitle" : readOnly ? "tournament.stepInactiveParticipantAction" : state.inviteAccessRequired ? "tournament.visibilityInvite" : "tournament.stepSignInAction");
    } else if (!state.registrationIsStatus && (canAct || state.saving || detail.status === "registration_open")) {
      actions = (
        <button type="button" ref={trigger} className={styles.primary}
          onClick={() => {
            if (!user) return;
            void prewarmPlatformCsrfToken();
            card.open(user.id);
          }}
          aria-haspopup="dialog"
          aria-expanded={confirming} disabled={Boolean(state.saving) || !canAct}
          aria-busy={state.saving === "registration" || state.saving === "leave"}>
          {state.registrationLabel}
        </button>
      );
    }
  } else if (step === 1) {
    title = t(state.checkedIn ? "tournament.stepReadyDoneAction" : missed ? "cup.noVote"
      : !state.registered && current >= 1 ? "cup.noEntry" : "tournament.nextStepReady");
    copy = times[1];
    if (!readOnly && !state.readyIsStatus && (state.registered || current === 0)) {
      actions = (
        <button type="button" className={styles.primary} onClick={state.toggleReady}
          onFocus={state.warmReadyToken} onPointerEnter={state.warmReadyToken}
          disabled={state.readyDisabled} aria-busy={state.saving === "ready"}>
          {state.readyLabel}
        </button>
      );
    }
  } else if (step === 2) {
    title = t(state.teamsFormed ? "tournament.stepFormedAction" : "cup.assembly");
    copy = t("cup.assemblyInfo");
  } else if (matchState) {
    title = team ? personal + " " + team.name : personal;
    copy = team ? "" : t("cup.watchingHint");
    actions = (
      <>
        <button type="button" className={styles.primary} onClick={onBoard}>{t(team ? "cup.myMatch" : "cup.watch")}</button>
        {team ? <button type="button" onClick={onTeam}>{t("cup.roster")}</button> : null}
      </>
    );
  } else {
    copy = formatRule(detail);
  }
  const alert = state.errorStep === (step === 0 ? "registration" : step === 1 ? "ready" : null) ? state.error : null;
  return (
    <section data-testid="registration-steps">
      {readOnly ? <p data-testid="tournament-read-only-workflow">{t("tournament.nextStepReadOnly")}</p> : null}
      <div data-testid={readOnly ? "tournament-read-only-registration" : undefined} role="group" aria-label={t("cup.stages")} className={styles.stages}>
        {labels.map((label, index) => (
          <button key={label} type="button" aria-controls="stage-detail" aria-pressed={step === index}
            aria-current={current === index && !state.terminal ? "step" : undefined}
            aria-label={label + " · " + times[index]} data-testid={"stage-" + index}
            onClick={() => setSelected(index)}>
            <Check aria-hidden="true" size={24} data-result={marks[index] ? "done" : index === 1 && missed ? "miss" : "idle"} />
            <span>{label}</span>
            <small><span>{times[index]}</span><span>{short[index]}</span></small>
          </button>
        ))}
      </div>
      <div id="stage-detail" className={styles.stageDetail} data-testid="ready-check-step"
        data-ready-check-phase={state.readyCheckPhase}
        data-ready-check-timer-mounted={state.readyCheckTimerMounted ? "true" : undefined}>
        <div aria-live="polite">
          <small>{matchState ? <><StatusIcon size={16} aria-hidden="true" />{t("cup.status")}</> : caption}</small>
          <h2 data-testid={matchState && state.registered && !team ? "tournament-team-unassigned" : undefined}>{title}</h2>
          {copy ? <p aria-disabled={step === 0 && !canAct ? true : undefined}>{copy}</p> : null}
          {alert ? <p role="alert">{alert}</p> : null}
        </div>
        {actions ? (
          <div className={styles.actions}>
            {step < 2 && remaining > 0 && (step === current || opening)
              ? <Countdown end={loadedAt + remaining} opens={opening} /> : null}
            {actions}
          </div>
        ) : null}
      </div>
      {confirming && step === 0 && canAct && !state.saving ? (
        <RegistrationConfirmation detail={detail} leaving={state.registered} profile={card.selected?.profile}
          cancel={() => { card.close(); trigger.current?.focus({ preventScroll: true }); }}
          confirm={() => { setSelected(0); card.close(); void state.register(); }} />
      ) : null}
    </section>
  );
}
