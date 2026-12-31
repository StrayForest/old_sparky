import { Check, Clock, Minus, Pencil, Plus, X } from "lucide-react";
import { createPortal } from "react-dom";
import { useState } from "react";

import { useI18n } from "@/components/i18n-provider";
import { winsRequired } from "@/lib/platform-api";
import type { Bracket, Match, Team } from "@/lib/types";
import { TeamCrest } from "./bracket-teams";

export type EditMode = "schedule" | "score" | null;
export type EditTarget = `round-${number}` | `match-${string}` | null;
export type EditorProps = {
  bracket: Bracket;
  teamsById: ReadonlyMap<string, Team>;
  numbers: ReadonlyMap<string, number>;
  workline: HTMLElement | null;
  busy: boolean;
  mode: EditMode;
  target: EditTarget;
  edit: (target: EditTarget) => void;
  mutate: (path: string, init: RequestInit, score?: {
    matchId: string;
    home: number;
    away: number;
  }) => Promise<boolean>;
  slug: string;
};

type ScheduleDraft = {
  date: string;
  time: string;
};

type ScheduleBounds = {
  min: string;
  max: string | null;
};

const moscowScheduleFormatter = new Intl.DateTimeFormat("ru-RU", {
  day: "2-digit",
  month: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  timeZone: "Europe/Moscow",
});

const scheduleInputFormatter = new Intl.DateTimeFormat("en-CA", {
  day: "2-digit",
  hour: "2-digit",
  hour12: false,
  minute: "2-digit",
  month: "2-digit",
  timeZone: "Europe/Moscow",
  year: "numeric",
});

export function matchTime(value: string) {
  return moscowScheduleFormatter.format(new Date(value)).replace(",", "");
}

function scheduleDraftFromIso(value: string | null): ScheduleDraft {
  if (!value) {
    return { date: "", time: "" };
  }
  const parts = scheduleInputFormatter.formatToParts(new Date(value));
  const part = (type: string) => parts.find((item) => item.type === type)?.value ?? "";
  return {
    date: `${part("year")}-${part("month")}-${part("day")}`,
    time: `${part("hour")}:${part("minute")}`,
  };
}

function scheduleDraftToIso(value: ScheduleDraft): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/u.test(value.date) || !/^\d{2}:\d{2}$/u.test(value.time)) {
    return null;
  }
  const parsed = new Date(`${value.date}T${value.time}:00+03:00`);
  return Number.isNaN(parsed.getTime()) ? null : parsed.toISOString();
}

function matchScheduleBounds(matches: Match[], affected: Match[]): ScheduleBounds {
  const ids = new Set(affected.map((match) => match.id));
  const sourceIds = new Set(affected.flatMap((match) => [match.homeSourceMatchId, match.awaySourceMatchId]));
  const sourceTimes: string[] = [];
  const dependentTimes: string[] = [];
  for (const item of matches) {
    if (!item.scheduledAt) continue;
    if (sourceIds.has(item.id)) sourceTimes.push(new Date(item.scheduledAt).toISOString());
    if (ids.has(item.homeSourceMatchId ?? "") || ids.has(item.awaySourceMatchId ?? "")) {
      dependentTimes.push(new Date(item.scheduledAt).toISOString());
    }
  }
  const now = new Date(Date.now() + 60_000);
  now.setUTCSeconds(0, 0);
  const minimum = [now.toISOString(), ...sourceTimes].sort().at(-1) as string;
  const maximum = dependentTimes.length ? dependentTimes.sort().at(0) ?? null : null;
  return { min: minimum, max: maximum };
}

function PencilButton({ label, busy, onClick }: { label: string; busy: boolean; onClick: () => void }) {
  return <button type="button" className="bracket-pencil" disabled={busy} onClick={onClick}
    aria-label={label} title={label}><Pencil size={16} aria-hidden="true" /></button>;
}

function Confirm({ label, busy, invalid, cancel }: {
  label: string; busy: boolean; invalid: boolean; cancel: () => void;
}) {
  const { t } = useI18n();
  return <>
    <button className="bracket-accept" type="submit" disabled={busy || invalid} aria-label={label} title={label}>
      <Check size={18} aria-hidden="true" />
    </button>
    <button type="button" disabled={busy} onClick={cancel} aria-label={t("common.cancel")}>
      <X size={16} aria-hidden="true" />
    </button>
  </>;
}

function ScheduleEditor({ bracket, busy, edit, match, mutate, round, slug, workline }: EditorProps & {
  match: Match; round?: boolean;
}) {
  const { t } = useI18n();
  const original = round ? match.roundScheduledAt : match.scheduledAt;
  const [draft, setDraft] = useState(() => scheduleDraftFromIso(original));
  const [inherit, setInherit] = useState(false);
  const [keep, setKeep] = useState(true);
  const matches = round ? bracket.matches.filter((item) => item.roundNumber === match.roundNumber) : [match];
  const overrides = matches.some((item) => item.scheduleOverride);
  const affected = matches.filter((item) => !round || !keep || !item.scheduleOverride);
  const { min, max } = matchScheduleBounds(bracket.matches, affected);
  const minDraft = scheduleDraftFromIso(min);
  const maxDraft = max ? scheduleDraftFromIso(max) : null;
  const iso = scheduleDraftToIso(draft);
  const invalid = Boolean((draft.date || draft.time) && (!iso || iso < min || (max && iso > max)));
  const changed = inherit || (round && overrides && !keep)
    || (!original ? Boolean(iso) || (!round && !match.scheduleOverride && Boolean(match.roundScheduledAt))
      : !iso || Date.parse(original) !== Date.parse(iso));
  const suffix = round ? match.roundNumber : `${match.roundNumber}-${match.matchOrder}`;
  const path = round ? `rounds/${match.roundNumber}/schedule` : `matches/${match.id}/schedule?return_bracket=summary`;

  return (
    <form className="match-schedule-controls" onSubmit={(event) => {
      event.preventDefault();
      if (busy || invalid || !changed) return;
      void mutate(`/tournaments/${slug}/${path}`, {
        method: "PATCH",
        body: JSON.stringify({
          expected_revision: bracket.revision,
          scheduled_at: inherit ? null : iso,
          ...(round ? { keep_overrides: keep } : inherit ? { inherit_round: true } : {}),
        }),
      });
    }}>
      <input type="date" disabled={busy} value={draft.date} min={minDraft.date} max={maxDraft?.date}
        aria-label={`${t(round ? "bracket.roundDate" : "bracket.matchDate")} ${suffix}`}
        onChange={(event) => { setInherit(false); setDraft({ ...draft, date: event.target.value }); }} />
      <input type="time" disabled={busy} value={draft.time}
        min={draft.date === minDraft.date ? minDraft.time : undefined}
        max={draft.date === maxDraft?.date ? maxDraft.time : undefined}
        aria-label={`${t(round ? "bracket.roundTime" : "bracket.matchTime")} ${suffix}`}
        onChange={(event) => { setInherit(false); setDraft({ ...draft, time: event.target.value }); }} />
      <Confirm label={t(round ? "bracket.saveRound" : "bracket.saveSchedule")} busy={busy}
        invalid={invalid || !changed} cancel={() => edit(null)} />
      {workline && createPortal(<div className="bracket-schedule-options">
        <button type="button" disabled={busy} onClick={() => {
          setInherit(false);
          setDraft({ date: "", time: "" });
        }}>{t("bracket.clear")}</button>
        {round && overrides && <label><input type="checkbox" checked={keep} disabled={busy}
          onChange={(event) => setKeep(event.target.checked)} />{t("bracket.keep")}</label>}
        {!round && match.scheduleOverride && <button type="button" disabled={busy} aria-pressed={inherit}
          onClick={() => { setInherit(true); setDraft(scheduleDraftFromIso(match.roundScheduledAt)); }}>
          {t("bracket.inherit")}
        </button>}
        {invalid && <small role="alert">{t("bracket.invalidSchedule")}</small>}
      </div>, workline)}
    </form>
  );
}

export function RoundHeader({ match, title, current, jump, ...props }: EditorProps & {
  match: Match; title: string; current: boolean; jump: () => void;
}) {
  const { t } = useI18n();
  const id = `round-${match.roundNumber}` as const;
  return <header className="bracket-round" data-round={match.roundNumber} data-current={current}>
    {props.mode === "schedule" && props.target === id
      ? <ScheduleEditor {...props} match={match} round key={match.roundScheduledAt} />
      : <>
        <button type="button" className="round-title" onClick={jump}>{current && <i />}{title}</button>
        {props.mode === "schedule" && <PencilButton busy={props.busy}
          label={t("bracket.editSchedule", { name: title })} onClick={() => props.edit(id)} />}
        <b>{match.matchFormat.toUpperCase()}</b>

      </>}
  </header>;
}

export function matchStatusKey(match: Match) {
  if (match.status === "completed") return "bracket.statusDone";
  if (match.status === "live") return "bracket.statusPlaying";
  if (match.scheduledAt) return "bracket.statusPlanned";
  return "bracket.statusWaiting";
}

export function MatchCard({ match, layoutIndex, openMatch, openTeam, highlight, ...props }: EditorProps & {
  match: Match;
  layoutIndex: number;
  highlight: "selected" | "route" | undefined;
  openMatch: () => void;
  openTeam: (id: string) => void;
}) {
  const { t } = useI18n();
  const { bracket, busy, edit, mode, mutate, slug, target } = props;
  const id = `match-${match.id}` as const;
  const name = t("bracket.match", { number: layoutIndex + 1 });
  const format = match.matchFormat.toUpperCase();
  const wins = winsRequired(match.matchFormat);
  const teams = [match.teamAId, match.teamBId].map((teamId) => teamId ? props.teamsById.get(teamId) : null);
  const [scores, setScores] = useState(["", ""]);
  const canScore = mode === "score" && wins > 0 && teams.every(Boolean)
    && (match.status === "completed" || (match.ready && ["scheduled", "live"].includes(match.status)));
  const scoring = canScore && target === id;
  const [home, away] = scores.map(Number);
  const invalid = scores.some((score) => !/^\d+$/u.test(score) || Number(score) > wins)
    || (home === wins && away === wins);
  const next = scoring && match.winnerTeamId ? bracket.matches.find((item) =>
    item.homeSourceMatchId === match.id || item.awaySourceMatchId === match.id) : null;
  const locked = Boolean(next && next.status !== "scheduled"
    && (Math.max(home, away) !== wins || (home > away ? match.teamAId : match.teamBId) !== match.winnerTeamId));
  const unchanged = (match.scoreA ?? 0) === home && (match.scoreB ?? 0) === away;

  const scoreFormId = `series-${layoutIndex}`;
  const scheduling = mode === "schedule" && target === id;
  const sourceIds = [match.homeSourceMatchId, match.awaySourceMatchId];
  const change = (index: number, value: string) => {
    const values = [...scores];
    values[index] = value;
    setScores(values);
  };

  return (
    <article className="match-frame" data-bracket-match-index={layoutIndex} data-testid="bracket-match"
      data-highlight={highlight} data-changing={scheduling || scoring} data-status={match.status}
      tabIndex={-1} aria-label={name}>

      <header className="match-meta">
        {scheduling ? <ScheduleEditor {...props} match={match} key={match.scheduledAt} /> : <>
          <b>#{layoutIndex + 1}</b>
          {scoring ? <>
            <span>{t("bracket.goal", { format, wins })}</span>
            <form id={scoreFormId} className="match-controls" onSubmit={(event) => {
              event.preventDefault();
              if (invalid || unchanged || locked || busy) return;
              void mutate(`/tournaments/${slug}/matches/${match.id}/report?return_bracket=summary`, {
                method: "POST",
                body: JSON.stringify({
                  home_score: home, away_score: away, series_score: true, expected_revision: bracket.revision,
                }),
              }, { matchId: match.id, home, away });
            }}>
              <Confirm label={t("bracket.saveScore")} busy={busy} invalid={invalid || locked || unchanged}
                cancel={() => edit(null)} />
            </form>
          </> : <>
            {match.scheduledAt && <time dateTime={match.scheduledAt}>{matchTime(match.scheduledAt)}</time>}
            {mode === "schedule" && <PencilButton label={t("bracket.editSchedule", { name })}
              busy={busy} onClick={() => edit(id)} />}
            {mode === "score" ? <PencilButton label={canScore ? t("bracket.editScore", { name })
              : t("bracket.notReady", { name })} busy={busy || !canScore} onClick={() => {
              setScores([String(match.scoreA ?? 0), String(match.scoreB ?? 0)]);
              edit(id);
            }} /> : <span className="match-state" title={t(matchStatusKey(match))}>
              {match.status === "live" ? <i /> : match.status === "completed" ? <Check size={14} /> : <Clock size={13} />}
              <span>{t(matchStatusKey(match))}</span>
            </span>}
          </>}
        </>}
      </header>
      {teams.map((team, index) => {
        const points = index ? match.scoreB : match.scoreA;
        const source = props.numbers.get(sourceIds[index] ?? "");
        const label = team?.name ?? (source ? t("bracket.source", { number: source }) : t("bracket.statusWaiting"));
        const won = Boolean(team && match.status === "completed" && team.id === match.winnerTeamId);
        return (
          <div className="pair-line" data-win={won} key={index}>
            {team && !mode
              ? <button type="button" className="club-emblem" disabled={busy}
                aria-label={t("bracket.roster", { name: team.name })} onClick={() => openTeam(team.id)}>
                <TeamCrest team={team} />
              </button> : <TeamCrest team={team} />}
            {mode ? <span className="team-name-label" data-testid="bracket-team-name">{label}</span>
              : <button type="button" className="team-name-label" data-testid="bracket-team-name"
                title={label} disabled={busy} aria-label={index ? `${name} · ${label}` : name}
                onClick={openMatch}>{label}</button>}
            {scoring ? <span className="series-input">
              <button type="button" aria-label={t("bracket.minus", { name: label })} disabled={busy || Number(scores[index]) <= 0}
                onClick={() => change(index, String(Math.max(0, Number(scores[index]) - 1)))}><Minus size={14} /></button>
              <input type="number" form={scoreFormId} inputMode="numeric" min="0" max={wins}
                aria-label={t(index ? "tournament.awayScore" : "tournament.homeScore")} value={scores[index]}
                disabled={busy} onChange={(event) => change(index, event.target.value)} />
              <button type="button" aria-label={t("bracket.plus", { name: label })} disabled={busy || Number(scores[index]) >= wins}
                onClick={() => change(index, String(Math.min(wins, Number(scores[index]) + 1)))}><Plus size={14} /></button>
            </span> : <strong className="score-value">{team && match.status !== "scheduled" ? points ?? "–" : "–"}</strong>}
          </div>
        );
      })}
      {scoring && (invalid || locked) && props.workline && createPortal(<small role="alert">
        {locked ? t("bracket.scoreLocked") : t("bracket.invalidScore", { wins })}
      </small>, props.workline)}
    </article>
  );
}
