import { ArrowRightLeft, Bolt, ChevronLeft, ChevronRight, Crown, GitFork, Search, Eye, Feather, Flame, Gem, Shield, Star, Sun, Triangle, UserRound, Users } from "lucide-react";
import { useEffect, useEffectEvent, useRef, useState } from "react";

import { useI18n } from "@/components/i18n-provider";
import { CspImage } from "@/components/media/csp-image";
import { DeadlockHeroImage } from "@/components/media/deadlock-hero-image";
import { ProfileCard } from "@/components/profile/editor/player-card";
import { RoleIcon } from "@/components/profile/editor/profile-editor-shared";
import { usePlayerCard } from "@/components/profile/editor/use-player-card";
import { deadlockRankIconPath, deadlockRankPlaceholderPath, roleOptions } from "@/lib/deadlock";
import { getTournamentBracket } from "@/lib/platform-api";
import type { Bracket, Team, TeamMember } from "@/lib/types";

const symbols = [Bolt, Sun, Flame, Triangle, Eye, Feather, Gem, Crown, Shield, Star];

function MemberGameplay({ member }: { member: TeamMember }) {
  if (!member.roles?.length && !member.heroes?.length) return null;
  return <span className="roster-gameplay">
    <span className="roster-heroes">
      {member.heroes?.slice(0, 3).map((hero) => <DeadlockHeroImage key={hero} heroName={hero}
        alt={hero} title={hero} width={39} height={39} />)}
    </span>
    <span className="roster-roles">
      {roleOptions.map((role) => member.roles?.includes(role)
        ? <span className="roster-role" key={role}><RoleIcon role={role} size={14} />{role}</span>
        : <span aria-hidden="true" key={role} />)}
    </span>
  </span>;
}

export function TeamCrest({ team }: { team?: Team | null }) {
  const identity = team?.seed ?? (team?.id ? Array.from(team.id).reduce((sum, char) => sum + char.charCodeAt(0), 0) : 0);
  const SymbolIcon = team ? symbols[identity % symbols.length] : Users;
  return <span className="bracket-crest" aria-hidden="true" data-color={team ? identity % 7 : undefined}>
    <SymbolIcon />
  </span>;
}

export function BracketTeams({ bracket, initialTeamId, slug, inviteCode, back, origin, find,
  actorUserId, ownTeamId, teams: supplied }: {
  bracket: Bracket;
  initialTeamId?: string;
  actorUserId: string | null;
  ownTeamId?: string | null;
  teams: Team[];
  slug: string;
  inviteCode?: string;
  back: () => void;
  origin?: string;
  find: (id: string) => void;
}) {
  const { t } = useI18n();
  const [teamId, setTeamId] = useState(initialTeamId);
  const [limit, setLimit] = useState(60);
  const card = usePlayerCard(actorUserId, slug);
  const [query, setQuery] = useState("");
  const [request, setRequest] = useState(0);
  const [loaded, setLoaded] = useState<{ id: string; team: Team | null }>();
  const roster = useRef<HTMLElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const mine = ownTeamId === undefined
    ? supplied.find((team) => team.members.some((member) => member.userId === actorUserId))?.id
      ?? (loaded?.team?.members.some((member) => member.userId === actorUserId) ? loaded.id : undefined)
    : ownTeamId;
  const source = supplied.length ? supplied : bracket.teams;
  const term = query.trim().toLowerCase();
  const matches = source.filter((team) => team.name.toLowerCase().includes(term));
  const selected = matches.find((team) => team.id === (teamId ?? (term ? undefined : mine))) ?? matches[0];
  const missingId = selected?.members.length ? undefined : selected?.id;
  const team = missingId ? loaded?.id === missingId ? loaded.team : undefined : selected;
  const members = team?.members ?? [];
  const userId = members.find((member) => member.userId === card.selected?.userId)?.userId;
  const profile = card.selected?.profile;
  const rosterKey = JSON.stringify([selected?.id, members.map((member) => member.userId)]);
  const closeCard = useEffectEvent(card.close);
  const hoverTimer = useRef<number | null>(null);

  function cancelHover() {
    if (hoverTimer.current !== null) window.clearTimeout(hoverTimer.current);
    hoverTimer.current = null;
  }
  function prepare(id: string) {
    cancelHover();
    if (!userId && actorUserId) card.prepare(id);
  }
  // An incoming lineup can appear below a stationary cursor. Warm only on
  // deliberate movement and dwell, once until the pointer leaves the row.
  function hover(event: React.PointerEvent, id: string) {
    if (userId || !actorUserId || hoverTimer.current !== null || event.pointerType !== "mouse"
      || event.buttons || !(event.movementX || event.movementY)) return;
    hoverTimer.current = window.setTimeout(() => card.prepare(id), 100);
  }
  useEffect(() => () => {
    cancelHover();
    closeCard();
  }, [rosterKey, actorUserId, slug]);

  useEffect(() => {
    if (!missingId) return;
    const controller = new AbortController();
    void getTournamentBracket(slug, {}, { teamsView: "full", teamId: missingId, inviteCode, signal: controller.signal })
      .then((result) => {
        if (controller.signal.aborted) return;
        const team = result && result.tournamentId === bracket.tournamentId && result.revision >= bracket.revision
          ? result.teams.find((item) => item.id === missingId) : undefined;
        setLoaded({ id: missingId, team: team ?? null });
      })
      .catch(() => { if (!controller.signal.aborted) setLoaded({ id: missingId, team: null }); });
    return () => {
      controller.abort();
      setLoaded(undefined);
    };
  }, [slug, inviteCode, bracket.tournamentId, bracket.revision, request, missingId]);

  const number = origin && [...bracket.matches].sort((a, b) => a.roundNumber - b.roundNumber || a.matchOrder - b.matchOrder)
    .findIndex((match) => match.id === origin) + 1;
  const choose = (id?: string) => {
    setTeamId(id);
    card.close();
    requestAnimationFrame(() => roster.current?.focus());
  };
  return <section className="bracket-directory" data-detail={Boolean(teamId)}>
    <div className="directory-heading">
      <h2>{t("bracket.teams")}</h2>
      {mine && <button type="button" onClick={() => { setQuery(""); choose(mine); }}><Shield size={16} />{t("tournament.myTeam")}</button>}
    </div>
    {number ? <button className="roster-origin" type="button" onClick={back}>
      <ChevronLeft size={16} />{t("bracket.backMatch", { number })}
    </button> : null}
    {!source.length ? <p>{t("bracket.noRoster")}</p> : <div className="bracket-team-layout">
      <aside>
        <label><Search size={16} /><input type="search" aria-label={t("bracket.searchTeam")} placeholder={t("bracket.searchTeam")}
          value={query} onChange={(event) => {
            setQuery(event.target.value);
            setTeamId(undefined);
            card.close();
            setLimit(60);
            list.current?.scrollTo(0, 0);
          }} /></label>
        <div className="bracket-count"><span>{t("bracket.allTeams")}</span><b>{matches.length.toLocaleString("ru")}</b></div>
        <div className="bracket-team-list" ref={list} onScroll={(event) => {
          const el = event.currentTarget;
          if (el.scrollHeight - el.scrollTop - el.clientHeight < 120) setLimit((value) => value + 60);
        }}>
          {matches.length ? matches.slice(0, limit).map((team) => <button key={team.id} type="button"
            aria-pressed={team.id === selected?.id} onClick={() => choose(team.id)}>
            <TeamCrest team={team} /><span>{team.name}{team.id === mine && <small>{t("bracket.mine")}</small>}</span>
            <ChevronRight size={16} />
          </button>) : t("bracket.noResults")}
        </div>
      </aside>
      <section ref={roster} tabIndex={-1} aria-label={selected && t("bracket.roster", { name: selected.name })}>
        <button type="button" className="all-teams" onClick={() => choose()}>
          <ChevronLeft size={16} />{t("bracket.allTeams")}
        </button>
        {selected && <header><TeamCrest team={selected} /><div><h3>{selected.name}</h3>
          {members.length > 0 && <small>{t("bracket.members", { count: members.length })}</small>}</div>
          <button type="button" aria-label={t("bracket.find")} onClick={() => find(selected.id)}>
            <GitFork size={16} /><span>{t("bracket.find")}</span>
          </button>
        </header>}
        {!selected ? null : team === undefined ? <div className="roster-pending" aria-busy="true" />
          : team === null ? <div role="alert">{t("bracket.rosterFailed")}
            <button type="button" onClick={() => { setLoaded(undefined); setRequest(request + 1); }}>
              {t("common.retry")}
            </button></div>
          : !members.length ? <p>{t("bracket.noRoster")}</p> : (
            <div className="bracket-squad" data-selected={Boolean(userId)}>
              <div>
                {[false, true].map((reserve) => {
                  const rows = members.filter((member) => member.isSubstitute === reserve);
                  return rows.length > 0 && <div key={String(reserve)}>
                    {reserve && <h4>{t("common.reserve")}</h4>}
                    {rows.map((member) => <button type="button" key={member.userId}
                      aria-expanded={member.userId === userId}
                      aria-busy={member.userId === userId && profile === undefined}
                      onPointerMove={(event) => hover(event, member.userId)}
                      onPointerLeave={cancelHover} onPointerCancel={cancelHover}
                      onPointerDown={() => prepare(member.userId)} onFocus={() => prepare(member.userId)}
                      onClick={() => {
                        // Keyboard activation can arrive while the pointer is over a different row.
                        cancelHover();
                        if (member.userId === userId) card.close();
                        else card.open(member.userId);
                      }}>
                      <span className="roster-person">
                        {member.avatarUrl
                          ? <CspImage alt="" width={38} height={38} src={member.avatarUrl} /> : <UserRound size={38} />}
                        {member.isCaptain && <Crown size={18} aria-label={t("bracket.captain")} />}
                        {member.isSubstitute && <ArrowRightLeft size={18} aria-hidden="true" />}
                        <span className="roster-name" title={member.handle}>{member.handle}</span>
                        {selected?.id === mine && member.userId === actorUserId && <em>{t("bracket.me")}</em>}
                      </span>
                      {member.rank && <small className="roster-rank"><CspImage alt="" width={31} height={31}
                        src={deadlockRankIconPath(member.rank)}
                        onError={(event) => { event.currentTarget.src = deadlockRankPlaceholderPath; }} />
                        {member.rank} {member.subrank}</small>}
                      <MemberGameplay member={member} />
                      {member.userId === userId ? <ChevronLeft size={17} /> : <ChevronRight size={17} />}
                    </button>)}
                  </div>;
                })}
              </div>
              {userId && (
                <div className="roster-player" aria-live="polite" aria-busy={profile === undefined}>
                  {profile ? (
                    <article key={profile.id} tabIndex={-1} ref={focusPlayer}
                      data-testid={profile.gameplayFrozen ? "gameplay-frozen" : undefined}>
                      <ProfileCard profile={profile} href={`/tournaments/${encodeURIComponent(slug)}/profiles/${encodeURIComponent(userId)}`} />
                    </article>
                  ) : profile === null ? <p role="status">{t("bracket.playerUnavailable")}</p> : null}
                </div>
              )}
            </div>
          )}
      </section>
    </div>}
  </section>;
}

function focusPlayer(element: HTMLElement | null) {
  element?.focus({ preventScroll: true });
  element?.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
}
