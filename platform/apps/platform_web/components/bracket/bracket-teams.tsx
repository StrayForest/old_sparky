import { Bolt, ChevronLeft, ChevronRight, Crown, GitFork, Search, Eye, Feather, Flame, Gem, Shield, Star, Sun, Triangle, UserRound, Users } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { useI18n } from "@/components/i18n-provider";
import { CspImage } from "@/components/media/csp-image";
import { ProfileContact } from "@/components/profile/public-profile-view";
import { PreparedMedia } from "@/components/media/prepared-media";
import { DeadlockHeroImage } from "@/components/media/deadlock-hero-image";
import { deadlockRankIconPath, deadlockRankPlaceholderPath } from "@/lib/deadlock";
import { getTournamentBracket, getTournamentPlayerProfile } from "@/lib/platform-api";
import type { Bracket, PlayerProfile, Team } from "@/lib/types";

const symbols = [Bolt, Sun, Flame, Triangle, Eye, Feather, Gem, Crown, Shield, Star];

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
  const [userId, setUserId] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [request, setRequest] = useState(0);
  const [loaded, setTeams] = useState<Team[] | null>();
  const complete = supplied.some((team) => team.members.length);
  const teams = complete ? supplied : loaded;
  const roster = useRef<HTMLElement>(null);
  const list = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (complete || !bracket.teams.length) return;
    const controller = new AbortController();
    void getTournamentBracket(slug, {}, { teamsView: "full", inviteCode, signal: controller.signal })
      .then((result) => {
        if (controller.signal.aborted) return;
        setTeams(result && result.tournamentId === bracket.tournamentId && result.revision >= bracket.revision
          ? result.teams : null);
      })
      .catch(() => { if (!controller.signal.aborted) setTeams(null); });
    return () => controller.abort();
  }, [slug, inviteCode, bracket.tournamentId, bracket.revision, bracket.teams.length, request, complete]);

  const mine = ownTeamId === undefined
    ? teams?.find((team) => team.members.some((member) => member.userId === actorUserId))?.id
    : ownTeamId;
  const source = teams ?? bracket.teams;
  const term = query.trim().toLowerCase();
  const matches = source.filter((team) => team.name.toLowerCase().includes(term));
  const selected = matches.find((team) => team.id === (teamId ?? (term ? undefined : mine))) ?? matches[0];
  const members = selected?.members ?? [];
  const number = origin && [...bracket.matches].sort((a, b) => a.roundNumber - b.roundNumber || a.matchOrder - b.matchOrder)
    .findIndex((match) => match.id === origin) + 1;
  const choose = (id?: string) => {
    setTeamId(id);
    setUserId(null);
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
            setUserId(null);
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
        {!selected ? null : teams === undefined ? <p role="status">{t("common.loading")}</p>
          : teams === null ? <div role="alert">{t("bracket.rosterFailed")}
            <button type="button" onClick={() => { setTeams(undefined); setRequest(request + 1); }}>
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
                      onClick={() => setUserId(member.userId === userId ? null : member.userId)}>
                      {member.avatarUrl
                        ? <CspImage alt="" width={32} height={32} src={member.avatarUrl} /> : <UserRound size={32} />}
                      <span>{member.handle}{selected?.id === mine && member.userId === actorUserId && <em>{t("bracket.me")}</em>}</span>
                      {member.isCaptain && <Crown size={16} aria-label={t("bracket.captain")} />}
                      {member.rank && <small><CspImage alt="" width={28} height={28}
                        src={deadlockRankIconPath(member.rank)}
                        onError={(event) => { event.currentTarget.src = deadlockRankPlaceholderPath; }} />
                        {member.rank} {member.subrank}</small>}
                      {member.userId === userId ? <ChevronLeft size={16} /> : <ChevronRight size={16} />}
                    </button>)}
                  </div>;
                })}
              </div>
              {userId && <PlayerCard key={userId} slug={slug} userId={userId} />}
            </div>
          )}
      </section>
    </div>}
  </section>;
}

function PlayerCard({ slug, userId }: { slug: string; userId: string }) {
  const { t } = useI18n();
  const [profile, setProfile] = useState<PlayerProfile | null>();
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    panel.current?.focus();
    const controller = new AbortController();
    // Only the scoped profile endpoint authorizes these fields. Never forward a bearer invite.
    void getTournamentPlayerProfile(slug, userId, {}, controller.signal)
      .then((value) => { if (!controller.signal.aborted) setProfile(value?.id === userId ? value : null); })
      .catch(() => { if (!controller.signal.aborted) setProfile(null); });
    return () => controller.abort();
  }, [slug, userId]);
  return <div ref={panel} tabIndex={-1} aria-live="polite">
    {profile ? <article className="squad-profile" data-testid={profile.gameplayFrozen ? "gameplay-frozen" : undefined}>
      <div className="squad-identity">
        <PreparedMedia alt="" className="squad-cover" descriptor={profile.bannerMedia} fallbackUrl={profile.bannerUrl}
          sizes="400px" />
        {profile.avatarUrl || profile.avatarMedia ? <PreparedMedia alt="" className="squad-avatar"
          descriptor={profile.avatarMedia} fallbackUrl={profile.avatarUrl} width={56} height={56} sizes="56px" />
          : <UserRound size={36} />}
        <div><strong><Link href={`/tournaments/${encodeURIComponent(slug)}/profiles/${encodeURIComponent(userId)}`}
          prefetch={false}>{profile.displayName}</Link></strong><small>{profile.contacts.find((item) => item.label === t("profile.region"))?.value}</small></div>
      </div>
      <div className="squad-stats">
        {profile.rank && <CspImage src={deadlockRankIconPath(profile.rank)} alt="" width={38} height={38} />}
        <div><small>{t("bracket.rank")}</small>{profile.rank || "–"} {profile.subrank}</div>
        <div><small>{t("bracket.playtime")}</small>{profile.hoursRange || "–"}</div>
      </div>
      <div className="squad-roles">{profile.roles.map((role) => <span key={role}>{role}</span>)}</div>
      <div className="squad-heroes">{profile.heroes.slice(0, 3).map((hero) =>
        <div key={hero}><DeadlockHeroImage alt="" heroName={hero} fill sizes="112px" /><span>{hero}</span></div>)}</div>
      <div className="squad-contacts">{profile.contacts.filter((item) =>
        (item.label === "Discord" && profile.showDiscord) || (item.label === "Telegram" && profile.showTelegram))
        .map((item) => <ProfileContact key={item.label} contact={item} />)}</div>
    </article>
      : <p>{t(profile === null ? "bracket.playerUnavailable" : "common.loading")}</p>}
  </div>;
}
