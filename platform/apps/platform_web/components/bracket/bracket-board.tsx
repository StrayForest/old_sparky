"use client";

import {
  CalendarClock, ChevronLeft, ChevronRight, GitFork, Hand, Info, LocateFixed, Map as MapIcon,
  Maximize, Minimize, Minus, Pencil, Play, Plus, Search, Trophy,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { PointerEvent as ReactPointerEvent } from "react";

import { useI18n } from "@/components/i18n-provider";
import { useCspNonce } from "@/components/security/csp-nonce-provider";
import {
  getTournamentBracket,
  PlatformApiError,
  platformApiMessage,
  platformApiRequest,
  updatedBracket,
} from "@/lib/platform-api";
import type { Bracket, Match, Team } from "@/lib/types";
import { MatchCard, RoundHeader, matchStatusKey } from "./bracket-editors";
import type { EditMode, EditTarget, EditorProps } from "./bracket-editors";
import { BracketTeams, TeamCrest } from "./bracket-teams";

import "./bracket.css";

const PANNING_IGNORE_SELECTOR = "button:not(.team-name-label),input,select,textarea,a,[role='button']";
const initialSize = { width: 1016, height: 523 };

type PanState = {
  pointerId: number;
  x: number;
  y: number;
  scrollLeft: number;
  scrollTop: number;
} | null;

type BoardView = "bracket" | "teams";
type Navigation = { teamId?: string; matchId?: string; focusId?: string };

function readOnlyBracket(bracket: Bracket): Bracket {
  return {
    ...bracket,
    canManage: false,
    capabilities: { canManage: false, canReportMatches: false, canScheduleMatches: false },
  };
}

type GridPosition = {
  tournamentId: string;
  selectedId: string;
  expanded: boolean;
  zoom: number | null;
  size: { width: number; height: number };
  scroll?: { x: number; y: number };
};

type BoardProps = Navigation & {
  slug: string;
  initialBracket?: Bracket | null;
  inviteCode?: string;
  view: BoardView;
  teams: Team[];
  actorUserId: string | null;
  ownTeamId?: string | null;
  rail: HTMLElement | null;
  onViewChange: (view: BoardView, target?: Navigation) => void;
  onBracketChange: (bracket: Bracket) => void;
};

export function BracketBoard(props: BoardProps) {
  const { t } = useI18n();
  const [position, setPosition] = useState<GridPosition | null>(null);
  const { initialBracket, view, actorUserId, teams, onViewChange, teamId, matchId, slug, inviteCode } = props;
  const bracket = initialBracket;
  if (!bracket || (!bracket.matches.length && view === "bracket")) {
    return <section className="bracket-empty-state" data-testid="bracket-empty">
      <strong>{t("tournament.bracketEmpty")}</strong><span>{t("bracket.noFabricatedData")}</span>
    </section>;
  }
  if (view === "teams") {
    return <BracketTeams key={JSON.stringify([slug, inviteCode, actorUserId, teamId, bracket.revision])} bracket={bracket} initialTeamId={teamId} actorUserId={actorUserId} ownTeamId={props.ownTeamId}
      teams={teams} slug={slug} inviteCode={inviteCode}
      origin={matchId} back={() => onViewChange("bracket", { matchId })}
      find={(id) => onViewChange("bracket", { teamId: id })} />;
  }
  const match = matchId && bracket.matches.find((item) => item.id === matchId);
  const previous = position?.tournamentId === bracket.tournamentId ? position : null;
  if (match) return <MatchSpotlight match={match} bracket={bracket} navigate={onViewChange}
    back={() => onViewChange("bracket", { focusId: previous?.selectedId ?? match.id })}
    find={() => {
      setPosition(previous && { ...previous, selectedId: match.id, scroll: undefined, zoom: null });
      onViewChange("bracket", { focusId: match.id });
    }} />;
  return <Grid key={`${slug}:${props.focusId ?? teamId ?? ""}`} {...props} bracket={bracket}
    restore={previous?.selectedId === props.focusId ? previous : null} savePosition={setPosition} />;
}

function MatchSpotlight({ match, bracket, navigate, back, find }: {
  match: Match; bracket: Bracket; navigate: BoardProps["onViewChange"];
  back: () => void;
  find: () => void;
}) {
  const { t } = useI18n();
  const { matches, rounds, titles, numbers, final } = graph(bracket, t);
  const number = numbers.get(match.id);
  const next = matches.find((item) => [item.homeSourceMatchId, item.awaySourceMatchId].includes(match.id));
  const winner = match.status === "completed" && bracket.teams.find((team) => team.id === match.winnerTeamId);
  const side = (id: string | null, source: string | null) => {
    const team = bracket.teams.find((item) => item.id === id);
    const previous = source ? numbers.get(source) : null;
    return <button type="button" className="big-club"
      aria-label={team ? t("bracket.roster", { name: team.name }) : undefined}
      disabled={!team && !previous} onClick={() => team
        ? navigate("teams", { teamId: team.id, matchId: match.id })
        : navigate("bracket", { matchId: source ?? undefined })}>
      <TeamCrest team={team} />
      <b>{team?.name ?? (previous ? t("bracket.source", { number: previous }) : t("bracket.statusWaiting"))}</b>
    </button>;
  };
  return <section className="bracket-detail" onKeyDown={(event) => { if (event.key === "Escape") back(); }}>
    <div className="match-back">
      <button type="button" onClick={back}><ChevronLeft size={16} />{t("bracket.back")}</button>
      <button type="button" onClick={find}><LocateFixed size={16} />{t("bracket.find")}</button>
    </div>
    <div className="match-heading">
      <h2>{t("bracket.match", { number })}</h2>
      {match.scheduledAt && <time dateTime={match.scheduledAt}><CalendarClock size={16} />
        {new Intl.DateTimeFormat("ru", { dateStyle: "long", timeStyle: "short", timeZone: "Europe/Moscow" })
          .format(new Date(match.scheduledAt))} {t("bracket.moscow")}
      </time>}
    </div>
    <div className="bracket-versus">
      {side(match.teamAId, match.homeSourceMatchId)}
      <div className="match-points" data-status={match.status}>
        <span>{match.status === "live" && <i />}{t(matchStatusKey(match))}</span>
        <strong>{match.status === "scheduled" ? "–" : match.scoreA ?? "–"} <em>:</em> {match.status === "scheduled" ? "–" : match.scoreB ?? "–"}</strong>
        <small>{titles[rounds.indexOf(match.roundNumber)]} · {match.matchFormat.toUpperCase()}</small>
      </div>
      {side(match.teamBId, match.awaySourceMatchId)}
    </div>
    {winner && next && <button type="button" onClick={() => navigate("bracket", { focusId: next.id })}>
      <GitFork size={16} />{t("bracket.next", { number: numbers.get(next.id), name: winner.name })}<ChevronRight size={16} />
    </button>}
    {winner && match === final && bracket.tournamentStatus === "completed" &&
      <strong className="bracket-winner">{t("bracket.winner", { name: winner.name })}</strong>}
  </section>;
}

function graph(bracket: Bracket, t: ReturnType<typeof useI18n>["t"]) {
  const matches = [...bracket.matches].sort((a, b) => a.roundNumber - b.roundNumber || a.matchOrder - b.matchOrder);
  const rounds = [...new Set(matches.map((match) => match.roundNumber))];
  const byRound = new Map<number, Match[]>(rounds.map((round) => [round, []]));
  const lastFor = new Map<string, Match>();
  for (const match of matches) {
    byRound.get(match.roundNumber)!.push(match);
    if (match.teamAId) lastFor.set(match.teamAId, match);
    if (match.teamBId) lastFor.set(match.teamBId, match);
  }
  const groups = [...byRound.values()];
  const active = matches.find((match) => match.status === "live")
    ?? matches.find((match) => match.status !== "completed" && match.ready) ?? matches[0];
  const final = groups.at(-1)?.length === 1 ? matches.at(-1) : null;
  const labels = [t("tournament.finalLabel"), t("bracket.semi"), t("bracket.quarter")];
  const titles = rounds.map((round, index) => (final && labels[rounds.length - index - 1]) || t("bracket.round", { round }));
  const numbers = new Map(matches.map((match, index) => [match.id, index + 1]));
  const teamsById = new Map(bracket.teams.map((team) => [team.id, team]));
  return { matches, rounds, groups, titles, numbers, teamsById, final, active, lastFor };
}

function Grid({ bracket, slug, inviteCode, rail, teamId, ownTeamId, focusId, onViewChange, onBracketChange,
  restore, savePosition }: BoardProps & {
  bracket: Bracket;
  restore: GridPosition | null;
  savePosition: (position: GridPosition) => void;
}) {
  const { t } = useI18n();
  const nonce = useCspNonce();
  const model = useMemo(() => graph(bracket, t), [bracket, t]);
  const { matches, rounds, titles, teamsById, numbers, final, groups, active, lastFor } = model;
  const own = lastFor.get(ownTeamId ?? "");
  const initial = matches[(numbers.get(focusId ?? "") ?? 0) - 1] ?? lastFor.get(teamId ?? "") ?? own ?? active;
  const [selectedId, setSelectedId] = useState(initial.id);
  const selected = matches[(numbers.get(selectedId) ?? 0) - 1] ?? active;
  const [zoom, setZoom] = useState<number | null>(restore?.zoom ?? null);
  const [mode, setMode] = useState<EditMode>(null);
  const [target, setTarget] = useState<EditTarget>(null);
  const [query, setQuery] = useState("");
  const [showMap, setShowMap] = useState(false);
  const [expanded, setExpanded] = useState(restore?.expanded ?? false);
  const [guide, setGuide] = useState(false);
  const zoomPoint = useRef<{ x: number; y: number; col: number; row: number; index: number } | null>(null);
  const [notice, setNotice] = useState("");
  const [workline, setWorkline] = useState<HTMLDivElement | null>(null);
  const [measuredSize, setSize] = useState(restore?.size);
  const size = measuredSize ?? initialSize;
  const firstLayout = useRef(!restore);
  const [scroll, setScroll] = useState(restore?.scroll ?? { x: 0, y: 0 });
  const pendingScroll = useRef(restore?.scroll);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [panning, setPanning] = useState(false);
  const shellRef = useRef<HTMLElement | null>(null);
  const panState = useRef<PanState>(null);
  const activeMutation = useRef<AbortController | null>(null);
  const bracketEtag = useRef<string | null>(null);
  const suppressClick = useRef(false);
  useEffect(() => {
    const shell = shellRef.current;
    if (!shell) return;
    const observer = new ResizeObserver(() => {
      const width = shell.clientWidth;
      const height = Math.max(1, shell.clientHeight - 43);
      setSize((prev) => prev?.width === width && prev.height === height ? prev : { width, height });
    });
    observer.observe(shell);
    return () => observer.disconnect();
  }, [guide]);
  useEffect(() => {
    bracketEtag.current = null;
    setBusy(false);
    return () => {
      activeMutation.current?.abort();
      activeMutation.current = null;
    };
  }, [inviteCode, slug]);

  const mutate = useCallback(async (
    path: string,
    init: RequestInit,
    score?: Parameters<typeof updatedBracket>[2],
  ) => {
    // Keep a single writer through the optional read. Never join a previous
    // refresh or use its validator for a graph supplied by the mutation.
    if (!bracket || activeMutation.current) {
      return false;
    }
    const controller = new AbortController();
    activeMutation.current = controller;
    setBusy(true);
    setError(null);
    let denied = false;
    const revokeManagement = () => {
      if (denied || controller.signal.aborted) return;
      denied = true;
      bracketEtag.current = null;
      setMode(null);
      setTarget(null);
      setNotice("");
      setError(t("bracket.accessDenied"));
      onBracketChange(readOnlyBracket(bracket));
    };
    try {
      let result: unknown;
      let conflict: PlatformApiError | undefined;
      try {
        result = await platformApiRequest(path, { ...init, signal: controller.signal });
      } catch (caught) {
        if (caught instanceof PlatformApiError && (caught.status === 401 || caught.status === 403)) {
          revokeManagement();
        } else if (caught instanceof PlatformApiError && caught.status === 409) {
          conflict = caught;
        } else if (!(caught instanceof SyntaxError)) {
          throw caught;
        }
      }
      if (controller.signal.aborted) {
        return false;
      }
      const reported = updatedBracket(result, bracket, score);
      let etag: string | null = null;
      const next = reported ?? await getTournamentBracket(slug, {}, {
        teamsView: "summary",
        inviteCode,
        signal: controller.signal,
        ifNoneMatch: bracketEtag.current,
        cachedBracket: denied ? null : bracket,
        onResponse: (response) => {
          if (response.status === 401 || response.status === 403) revokeManagement();
          etag = response.headers.get("etag");
        },
      });
      if (controller.signal.aborted) {
        return false;
      }
      if (denied) {
        // A refresh can update results, but cannot undo the denied write's permission downgrade.
        if (next && next.tournamentId === bracket.tournamentId && next.revision >= bracket.revision) {
          onBracketChange(readOnlyBracket(next));
        }
        return false;
      }
      if (next && next.tournamentId === bracket.tournamentId && next.revision >= bracket.revision) {
        bracketEtag.current = etag;
        onBracketChange(next);
        if (!next.capabilities.canManage || next.tournamentStatus === "completed" || next.tournamentStatus === "cancelled"
          || (mode === "score" && !next.capabilities.canReportMatches)
          || (mode === "schedule" && !next.capabilities.canScheduleMatches)) {
          setMode(null);
          setTarget(null);
        }
      } else {
        setError(t("bracket.loadFailed"));
        return false;
      }
      if (conflict) {
        setError(platformApiMessage(conflict, t("bracket.actionFailed"), t("bracket.conflict")));
        return false;
      }
      const scored = score && next.matches.find((item) => item.id === score.matchId);
      if (next.revision === bracket.revision || (score && (!scored
        || (scored.scoreA ?? 0) !== score.home || (scored.scoreB ?? 0) !== score.away))) {
        setError(t("bracket.loadFailed"));
        return false;
      }
      setTarget(null);
      setNotice(t("bracket.saved"));
      return true;
    } catch (caught) {
      if (!controller.signal.aborted && !denied) {
        setError(t("bracket.actionFailed"));
      }
      return false;
    } finally {
      if (activeMutation.current === controller) {
        activeMutation.current = null;
        setBusy(false);
      }
    }
  }, [bracket, inviteCode, mode, onBracketChange, slug, t]);

  const beginPan = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    suppressClick.current = false;
    if (event.button !== 0 || event.pointerType === "touch") {
      return;
    }
    const target = event.target as HTMLElement | null;
    if (target?.closest(PANNING_IGNORE_SELECTOR)) {
      return;
    }
    const shell = shellRef.current;
    if (!shell) {
      return;
    }
    panState.current = {
      pointerId: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      scrollLeft: shell.scrollLeft,
      scrollTop: shell.scrollTop,
    };

  }, []);

  const movePan = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    const state = panState.current;
    const shell = shellRef.current;
    if (!state || !shell || state.pointerId !== event.pointerId) {
      return;
    }
    if (!suppressClick.current && Math.hypot(event.clientX - state.x, event.clientY - state.y) < 5) return;
    suppressClick.current = true;
    shell.setPointerCapture(event.pointerId);
    setPanning(true);
    event.preventDefault();
    shell.scrollLeft = state.scrollLeft - (event.clientX - state.x);
    shell.scrollTop = state.scrollTop - (event.clientY - state.y);
  }, []);

  const endPan = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    const shell = shellRef.current;
    if (panState.current?.pointerId === event.pointerId) {
      panState.current = null;
      setPanning(false);
      if (shell?.hasPointerCapture(event.pointerId)) {
        shell.releasePointerCapture(event.pointerId);
      }
    }
  }, []);

  const terminal = ["completed", "cancelled"].includes(bracket.tournamentStatus);
  const manage = !terminal && bracket.capabilities.canManage;
  const schedule = manage && bracket.capabilities.canScheduleMatches;
  const scores = manage && bracket.capabilities.canReportMatches;
  const current = rounds.indexOf(selected.roundNumber);
  const activeColumn = rounds.indexOf(active.roundNumber);
  const winner = final && final.status === "completed" && bracket.tournamentStatus === "completed" && final.winnerTeamId ? teamsById.get(final.winnerTeamId) : null;
  const shape = useMemo(() => dimensions(size.width, Boolean(mode)), [size.width, mode]);
  const scale = Math.max(mode ? .88 : .55, zoom ?? shape.fit);
  const geometry = useMemo(() => layout(model, size, shape, scale, selected), [model, size, shape, scale, selected]);
  const { column, cardWidth, width, cards } = geometry;
  const jump = useCallback((match: Match, keyboard = true) => {
    const index = numbers.get(match.id)! - 1;
    const card = cards[index];
    const shell = shellRef.current;
    if (!card || !shell) return;
    setSelectedId(match.id);
    if (keyboard) setQuery("");
    const offset = size.width < 738 && column <= size.width * .56
      ? (current === rounds.length - 2 ? .5 : -.5) * column : 0;
    let top = geometry.center - size.height / 2;
    if (firstLayout.current && measuredSize) {
      firstLayout.current = false;
      // On short screens the shell's center can be below the fold. Pan only
      // the initial grid, keeping the match below the sticky round headings.
      const visibleHeight = window.innerHeight - shell.getBoundingClientRect().top - 43;
      const cardBottom = card.y + 100 * scale;
      top = Math.max(top, Math.min(card.y - 8, cardBottom + 8 - visibleHeight));
    }
    shell.scrollTo(card.x + cardWidth / 2 + offset - size.width / 2, top);
    if (keyboard) requestAnimationFrame(() => shell.querySelector<HTMLElement>(
      `[data-bracket-match-index="${index}"]`)?.focus({ preventScroll: true }));
  }, [cards, cardWidth, column, current, geometry.center, measuredSize, numbers, rounds.length, scale, size]);
  const zoomAt = useCallback((value: number, x = size.width / 2, y = size.height / 2) => {
    const shell = shellRef.current;
    const next = Math.min(1.65, Math.max(mode ? .88 : .55, value));
    if (!shell || next === scale) return;
    const col = (shell.scrollLeft + x - geometry.pad) / column;
    const index = Math.max(0, Math.min(geometry.bands.length - 1, Math.floor(col)));
    const band = geometry.bands[index];
    const row = (shell.scrollTop + y - band.top) / band.height;
    zoomPoint.current = { x, y, col, row, index };
    setZoom(next);
  }, [size, mode, scale, column, geometry]);
  useEffect(() => {
    const shell = shellRef.current;
    if (!shell) return;
    const wheel = (event: WheelEvent) => {
      if (!event.deltaY || event.ctrlKey || event.metaKey) return;
      event.preventDefault();
      if (panState.current || (event.target as Element).closest("input,select,.bracket-pencil,.match-controls")) return;
      const rect = shell.getBoundingClientRect();
      const unit = event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? size.height : 1;
      const delta = Math.min(160, Math.max(-160, event.deltaY * unit));
      zoomAt(scale * Math.exp(-delta * .00155), event.clientX - rect.left, event.clientY - rect.top - 43);
    };
    shell.addEventListener("wheel", wheel, { passive: false });
    return () => shell.removeEventListener("wheel", wheel);
  }, [guide, scale, size.height, zoomAt]);
  useEffect(() => {
    if (pendingScroll.current) {
      shellRef.current?.scrollTo(pendingScroll.current.x, pendingScroll.current.y);
      pendingScroll.current = undefined;
      return;
    }
    const point = zoomPoint.current;
    zoomPoint.current = null;
    const band = point && geometry.bands[point.index];
    if (point && band) {
      shellRef.current?.scrollTo(geometry.pad + point.col * column - point.x,
        band.top + point.row * band.height - point.y);
    } else {
      jump(selected, false);
    }
  }, [jump, selected, geometry, column, guide]);
  const edit = (value: EditTarget) => {
    setTarget(value);
    setError(null);
    setNotice("");
    if (value) requestAnimationFrame(() => shellRef.current?.querySelector<HTMLInputElement>("input")?.focus());
  };
  const editor: EditorProps = {
    bracket, teamsById, numbers, workline, busy, target, edit, mutate, slug,
    mode: (mode === "schedule" ? schedule : scores) ? mode : null,
  };
  const toggle = (value: EditMode) => {
    edit(null);
    setMode(mode === value ? null : value);
  };
  const term = query.trim().toLowerCase();
  const results = useMemo(() => {
    const found: { index: number; names: string }[] = [];
    if (!term) return found;
    const number = Number(term.replace(/^(?:матч\s*)?[#№]?\s*/u, "")) - 1;
    for (const [index, match] of matches.entries()) {
      if (found.length >= 40 && index !== number) continue;
      const names = [match.teamAId, match.teamBId].map((id) => id ? teamsById.get(id)?.name : null);
      const entry = { index, names: names.filter(Boolean).join(" · ") };
      if (index === number) found.unshift(entry);
      else if (names.some((name) => name?.toLowerCase().includes(term))) found.push(entry);
      if (found.length >= 40 && (!Number.isInteger(number) || index >= number)) break;
    }
    return found.slice(0, 40);
  }, [term, matches, teamsById]);
  const count = (value: number, family: string) => {
    const plural = new Intl.PluralRules("ru").select(value);
    const unit = t(`bracket.${family}${plural === "one" ? 1 : plural === "few" ? 2 : 5}`);
    return t("bracket.teamsCount", { count: value.toLocaleString("ru"), unit });
  };
  const editing = target && matches.find((match) => target === `match-${match.id}`);
  const heading = editing ? t("bracket.match", { number: numbers.get(editing.id) })
    : titles[rounds.findIndex((round) => target === `round-${round}`)];
  const instructions = !heading ? ""
    : mode === "schedule" ? `${heading} · ${t("bracket.moscow")}`
    : `${heading} · ${editing?.matchFormat.toUpperCase()}${editing === final ? " · " + t("bracket.finalNotice") : ""}`;
  const focus = numbers.get(selected.id)! - 1;
  const row = groups[current].indexOf(selected);
  const origin = (row + .5) / groups[current].length;
  const jumpColumn = (i: number) => jump(groups[i][Math.floor(origin * groups[i].length)]);
  const left = Math.max(0, Math.floor((scroll.x - geometry.pad) / column));
  const right = Math.min(rounds.length - 1, Math.ceil((scroll.x + size.width - geometry.pad) / column) - 1);
  const scope = `bracket-layout-${stableNumericId(bracket.tournamentId)}`;
  const tracked = [teamId, ownTeamId, selected.winnerTeamId].find((id) => id && [selected.teamAId, selected.teamBId].includes(id));
  const route = new Set(tracked ? [selected.id] : [selected.id, selected.homeSourceMatchId, selected.awaySourceMatchId]);
  let cursor = selected;
  while (tracked && (cursor.homeSourceMatchId || cursor.awaySourceMatchId)) {
    const source = [cursor.homeSourceMatchId, cursor.awaySourceMatchId].find((id) => id
      && matches[(numbers.get(id) ?? 0) - 1]?.winnerTeamId === tracked);
    if (!source || route.has(source)) break;
    route.add(source);
    cursor = matches[numbers.get(source)! - 1];
  }
  const planned = new Set<string>();
  cursor = selected;
  for (let i = current + 1; i < groups.length; i++) {
    const next = groups[i].find((item) => item.homeSourceMatchId === cursor.id || item.awaySourceMatchId === cursor.id);
    if (!next) break;
    planned.add(cursor.id);
    cursor = next;
  }
  const visible = cards.filter(({ index, y, x, match }) => cards.length <= 128 || index === focus
    || target === `match-${match.id}` || (x + cardWidth >= scroll.x - column && x <= scroll.x + size.width + column
      && y >= scroll.y - 350 && y <= scroll.y + size.height + 350));
  const rendered = new Set(visible.map(({ match }) => match.id));
  const band = geometry.bands[current];
  if (guide) {
    return <section className="bracket-detail bracket-guide" onKeyDown={(event) => {
      if (event.key === "Escape") setGuide(false);
    }}>
      <button type="button" onClick={() => setGuide(false)}><ChevronLeft size={16} />{t("bracket.back")}</button>
      <h2>{t("bracket.guide")}</h2>
      <dl>{[Hand, GitFork, MapIcon, Search, Plus, LocateFixed].map((Icon, index) =>
        <div key={index}><dt><Icon size={18} />{t(`bracket.tip${index}`)}</dt>
          <dd>{t(`bracket.tip${index}Text`)}</dd></div>)}</dl>
    </section>;
  }
  const map = <BracketMap groups={groups} title={titles[current]} number={focus + 1}
    guide={() => { setExpanded(false); setGuide(true); }} disabled={busy || Boolean(target)}
    column={current} origin={origin} jump={jump} viewport={{ width: size.width / width, height: Math.min(1, size.height / band.height) }}
    offset={{ x: scroll.x / width, y: Math.max(0, Math.min(1 - size.height / band.height, (scroll.y - band.top) / band.height)) }} />;
  return (
    <div className="bracket-wrap" id={scope} data-expanded={expanded} data-mode={editor.mode ?? ""}
      data-compact={cardWidth / scale < 215} onKeyDown={(event) => {
        if (event.key !== "Escape" || busy) return;
        if (target) edit(null);
        else if (mode) toggle(null);
        else if (query) setQuery("");
        else setExpanded(false);
      }}>
      <style nonce={nonce ?? undefined}>{layoutCss(scope, geometry, visible, scale)}</style>
      {winner && <strong className="bracket-winner">{t("bracket.winner", { name: winner.name })}</strong>}
      <div className="bracket-tools">
        <div className="board-name">
          <h2>{t("tournament.bracketTitle")}</h2>
          <small>{[count(teamsById.size, "teams"), count(rounds.length, "rounds"), count(matches.length, "matches"),
            t("bracket.moscow")].join(" · ")}</small>
        </div>
        {(schedule || scores) && <div className="grid-manage">
          {schedule && <button type="button" data-testid="bracket-schedule-mode" disabled={busy}
            aria-pressed={editor.mode === "schedule"} onClick={() => toggle("schedule")}>
            <CalendarClock size={17} />{t("bracket.schedule")}
          </button>}
          {scores && <button type="button" className="manage-result" data-testid="bracket-score-mode" disabled={busy}
            aria-pressed={editor.mode === "score"} onClick={() => toggle("score")}>
            <Pencil size={16} />{t("bracket.score")}
          </button>}
        </div>}
        <div className="board-search">
          <label><Search size={17} />
            <input type="search" aria-label={t("bracket.search")} placeholder={t("bracket.search")} value={query}
              onChange={(event) => setQuery(event.target.value)} />
          </label>
          <button type="button" className="go-match" aria-label={t(own ? "bracket.matchMine" : "bracket.go")}
            onClick={() => jump(own ?? active)}>
            {own ? <LocateFixed size={18} /> : <Play size={16} />}<span>{t(own ? "bracket.matchMine" : "bracket.go")}</span>
          </button>
          <button type="button" className="bracket-expand" aria-label={t(expanded ? "bracket.collapse" : "bracket.expand")}
            onClick={() => setExpanded(!expanded)}>{expanded ? <Minimize size={18} /> : <Maximize size={18} />}</button>
        </div>
      </div>
      {term && <div className="bracket-results">
        {results.length ? results.map(({ index, names }) => <button key={index} type="button"
          onClick={() => jump(matches[index])}>#{index + 1} {names}</button>) : t("bracket.noResults")}
      </div>}
      {editor.mode && (notice || instructions) && <div className="bracket-workline">
        <span role="status">{notice || instructions}</span><div ref={setWorkline} />
      </div>}
      {error && <div className="bracket-error" role="alert">{error}</div>}
      {!expanded && rail && createPortal(map, rail)}
      {showMap && <div className="inline-map">{map}</div>}
      <section className={panning ? "bracket-shell is-panning" : "bracket-shell"}
        aria-label={t("tournament.bracketTitle")} tabIndex={0} data-testid="bracket-shell" data-measured={Boolean(measuredSize)}
        onScroll={(event) => {
          const shell = event.currentTarget;
          const i = Math.floor((shell.scrollLeft + size.width / 2 - geometry.pad) / column);
          const centerBand = geometry.bands[Math.max(0, Math.min(groups.length - 1, i))];
          const radius = Math.min(56 * scale, size.height / 4);
          const min = centerBand.top + radius - size.height / 2;
          const max = centerBand.top + centerBand.height - radius - size.height / 2;
          if (shell.scrollTop < min - 1 || shell.scrollTop > max + 1) {
            shell.scrollTop = Math.max(min, Math.min(max, shell.scrollTop));
          }
          setScroll({ x: shell.scrollLeft, y: shell.scrollTop });
        }}
        onClickCapture={(event) => {
          if (suppressClick.current && event.detail) {
            event.preventDefault();
            event.stopPropagation();
          }
        }}
        onPointerCancel={endPan} onPointerDown={beginPan} onPointerMove={movePan} onPointerUp={endPan} ref={shellRef}>
        <div className="bracket-viewport" data-testid="bracket-viewport">
          <div className="bracket-heads">
            {groups.map((group, i) => <RoundHeader {...editor} title={titles[i]} match={group[0]} key={group[0].id}
              current={activeColumn === i} jump={() => jumpColumn(i)} />)}
          </div>
          <div className="bracket-canvas">
            <svg className="bracket-lines" width={width} height={geometry.height} aria-hidden="true">
              {geometry.lines.map(({ id, next, d }) => (rendered.has(id) || rendered.has(next)) && <path key={id} d={d}
                className={planned.has(id) ? "planned-wire" : route.has(id) ? "active-wire" : undefined} />)}
            </svg>
            {visible.map(({ match, index }) => (
              <MatchCard {...editor} match={match} layoutIndex={index}
                key={`${match.id}-${match.teamAId}-${match.teamBId}-${scores}`}
                highlight={index === focus ? "selected" : route.has(match.id) ? "route" : undefined}
                openTeam={(id) => onViewChange("teams", { teamId: id })}
                openMatch={() => {
                  const shell = shellRef.current;
                  if (shell) savePosition({
                    tournamentId: bracket.tournamentId, selectedId: selected.id, expanded, zoom, size,
                    scroll: { x: shell.scrollLeft, y: shell.scrollTop },
                  });
                  onViewChange("bracket", { matchId: match.id });
                }} />
            ))}
          </div>
        </div>
      </section>
      <div className="floating-zoom" aria-label={t("bracket.zoomControls")}>
        <div className="grid-zoom">
          <button type="button" disabled={scale <= (mode ? .88 : .55)} onClick={() => zoomAt(scale - .15)}
            aria-label={t("tournament.bracketZoomOut")}><Minus size={16} /></button>
          <button type="button" onClick={() => setZoom(null)} aria-label={t("bracket.resetZoom")}>{Math.round(scale * 100)}%</button>
          <button type="button" disabled={scale >= 1.65} onClick={() => zoomAt(scale + .15)}
            aria-label={t("tournament.bracketZoomIn")}><Plus size={16} /></button>
        </div>
        <button type="button" aria-label={t("bracket.recenter")} onClick={() => jump(selected)}><LocateFixed size={17} /></button>
        <button type="button" className="map-toggle" aria-pressed={showMap} onClick={() => setShowMap(!showMap)}
          aria-label={t("bracket.map")}><MapIcon size={16} /></button>
        <span><GitFork size={15} />{left === right ? titles[left] : t("bracket.range", { first: left + 1, last: right + 1 })}</span>
        <div className="grid-jump">
          <button type="button" disabled={!current} aria-label={t("bracket.prevRound")}
            onClick={() => jumpColumn(current - 1)}><ChevronLeft size={16} /></button>
          <select aria-label={t("bracket.jump")} value={current} onChange={(event) => jumpColumn(Number(event.target.value))}>
            {titles.map((title, i) => <option value={i} key={title}>{title}</option>)}
          </select>
          <button type="button" disabled={current === groups.length - 1} aria-label={t("bracket.nextRound")}
            onClick={() => jumpColumn(current + 1)}><ChevronRight size={16} /></button>
          {final && <button type="button" onClick={() => jump(final)}><Trophy size={15} />{t("tournament.finalLabel")}</button>}
        </div>
      </div>
    </div>
  );
}

type CardPosition = { x: number; y: number; match: Match; index: number };

function dimensions(w: number, editing: boolean) {
  const columns = w < 738 ? 2 : w < 1500 ? 3 : 5;
  const step = w < 350 ? 194 : w < 498 ? 216 : w < 578 ? 274 : Math.max(316, w / columns);
  const card = w < 350 ? 168 : w < 498 ? 184 : w < 578 ? 222 : Math.min(330, Math.round(step * .76));
  const fit = editing && w < 550 ? 1 : Math.min(1, Math.max(.74, w / (columns * step)));
  return { card: Math.max(editing ? 300 : 0, card), step: Math.max(editing ? 330 : 0, step), fit };
}

function layout(model: ReturnType<typeof graph>, size: { width: number; height: number },
  shape: ReturnType<typeof dimensions>, scale: number, selected: Match) {
  const { groups, numbers, rounds } = model;
  const w = size.width;
  const cardWidth = shape.card * scale;
  const column = shape.step * scale;
  const width = Math.max(w, groups.length * column);
  const pad = (width - groups.length * column) / 2;
  // Center the selected branch. Far rounds stay compact even in an 8192-team tree.
  const current = rounds.indexOf(selected.roundNumber);
  const base = Math.max(0, Math.min(current - 1, groups.length - 3));
  const row = groups[current].indexOf(selected);
  const paired = current === base + 1 && groups[current].length % 2 === 0 && size.height >= 366 * scale;
  const pitch = groups.map((_, i) => 121 * scale * 2 ** Math.max(0, Math.min(2, i - base)));
  const heights = groups.map((group, i) => group.length * pitch[i]);
  const height = Math.max(size.height, ...heights);
  // When the whole tree fits, selecting a semifinal must not move the final off center.
  const axis = height === size.height ? .5 : (paired ? (row - row % 2 + 1) : row + .5) / groups[current].length;
  const center = Math.max(size.height / 2, Math.min(height - size.height / 2, axis * height));
  const bands = heights.map((h) => ({
    height: h,
    top: Math.max(0, Math.min(height - h, center - h * axis)),
  }));
  const cards: CardPosition[] = [];
  const lines: { id: string; next: string; d: string }[] = [];
  groups.forEach((group, i) => {
    const x = pad + i * column + (column - cardWidth) / 2;
    group.forEach((match, row) => {
      const cy = bands[i].top + pitch[i] * (row + .5);
      cards.push({ match, index: cards.length, x, y: cy - 50 * scale });
      const sources = [match.homeSourceMatchId, match.awaySourceMatchId];
      for (const id of sources) {
        if (!id) continue;
        const source = cards[(numbers.get(id) ?? 0) - 1];
        if (!source) continue;
        const edge = source.x + cardWidth;
        const sibling = sources.find((key) => key && key !== id);
        const other = sibling ? cards[(numbers.get(sibling) ?? 0) - 1] : null;
        const mid = other ? (source.y + other.y) / 2 + 50 * scale : cy;
        const shift = Math.abs(mid - cy) / (121 * scale);
        const fork = edge + (x - edge) * (shift < .001 ? .5 : .31);
        const turn = edge + (x - edge) * (.51 + .4 * shift / (1 + shift));
        const start = `M${edge} ${source.y + 50 * scale}H${fork}V${mid}`;
        lines.push({ id, next: match.id, d: start + (shift < .001 ? "" : `H${turn}V${cy}`) + `H${x}` });
      }
    });
  });
  return { cards, lines, width, height, column, cardWidth, pad, groups, center, bands };
}

function layoutCss(scope: string, model: ReturnType<typeof layout>, visible: CardPosition[], scale: number) {
  const { width, height, cardWidth, column, pad } = model;
  const rules = [
    `#${scope} .bracket-viewport{width:${width}px;height:${height + 43}px}`,
    `#${scope} .bracket-canvas{height:${height}px;background-size:${24 * scale}px ${24 * scale}px}`,
    `#${scope} .match-frame{width:${cardWidth / scale}px;transform:scale(${scale})}`,
  ];
  model.groups.forEach((group, index) => {
    if (Number.isInteger(group[0].roundNumber)) {
      rules.push(`#${scope} [data-round="${group[0].roundNumber}"]{left:${pad + index * column}px;width:${column}px}`);
    }
  });
  for (const { index, x, y } of visible) {
    rules.push(`#${scope} [data-bracket-match-index="${index}"]{left:${x}px;top:${y}px}`);
  }
  return rules.join("\n");
}

function BracketMap({ groups, title, number, column, origin, offset, viewport, jump, guide, disabled }: {
  guide: () => void;
  disabled: boolean;
  groups: Match[][];
  title: string;
  number: number;
  column: number;
  origin: number;
  offset: { x: number; y: number };
  viewport: { width: number; height: number };
  jump: (match: Match) => void;
}) {
  const { t } = useI18n();
  const width = groups.length * 16;
  return <section className="bracket-map">
    <strong>{t("bracket.map")}<button type="button" onClick={guide} disabled={disabled}
      aria-label={t("bracket.guide")} title={t("bracket.guide")}><Info size={15} /></button></strong>
    <button type="button" aria-label={t("bracket.mapHelp")} onClick={(event) => {
      const box = event.currentTarget.getBoundingClientRect();
      if (!event.detail) return jump(groups[column][Math.floor(origin * groups[column].length)]);
      const x = Math.floor(groups.length * (event.clientX - box.left) / box.width);
      const group = groups[Math.max(0, Math.min(groups.length - 1, x))];
      jump(group[Math.max(0, Math.min(group.length - 1, Math.floor(group.length * (event.clientY - box.top) / box.height)))]);
    }}>
      <svg viewBox={`0 0 ${width} 126`} preserveAspectRatio="none" aria-hidden="true">
        {groups.map((group, i) => {
          const count = Math.min(24, group.length);
          const next = Math.min(24, groups[i + 1]?.length ?? 0);
          const x = i * 16 + 8;
          return Array.from({ length: count }, (_, j) => {
            const y = 4 + (j + .5) * 118 / count;
            const y2 = next ? 4 + (Math.floor((j + .5) * next / count) + .5) * 118 / next : 0;
            return <g key={j}>
              {next > 0 && <path d={`M${x} ${y}h8V${y2}h8`} stroke="#3a476b" strokeWidth=".85" fill="none" />}
              <rect x={x - 4.5} y={y - 1.6} width="9" height="3.2"
                fill={i === column ? "#49cdb2" : i < column ? "#7972c9" : "#566784"} />
            </g>;
          });
        })}
        <rect x={offset.x * width} y={Math.min(.9, offset.y) * 118 + 4}
          width={Math.min(width, width * viewport.width)} height={Math.max(.1, viewport.height) * 118} />
        <circle cx={column * 16 + 8} cy={4 + origin * 118} r="2.7" fill="white" />
      </svg>
    </button>
    <small>{title} · {t("bracket.match", { number })}</small>
  </section>;
}

function stableNumericId(value: string): number {
  let hash = 2166136261;
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}
