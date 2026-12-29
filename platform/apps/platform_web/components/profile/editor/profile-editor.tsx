"use client";

import { useEffect, useState } from "react";
import { Crown, Gamepad2, MapPin, Send, ShieldCheck, Swords, UserRound } from "lucide-react";
import { useAuth } from "@/components/auth/auth-provider";
import { EditorTabs } from "@/components/editor/editor-tabs";
import { useI18n } from "@/components/i18n-provider";
import { DiscordIcon } from "@/components/icons/brand-icons";
import { ProfileAccessState } from "@/components/profile/profile-access-state";
import { ProfileContact } from "@/components/profile/public-profile-view";
import { playtimeOptions, rankOptions, roleOptions } from "@/lib/deadlock";
import { updateCurrentAccountProfile, type AccountProfileUpdatePayload } from "@/lib/platform-api";
import type { PlatformDeadlockDreamSlot } from "@/lib/platform-types";
import { updateCaptainProfile, updateTournamentProfile, type TournamentProfileUpdate } from "@/lib/profile-api";
import { parseProfileTab, profileTabs, type CaptainPreference, type ProfileTabId } from "@/lib/profile-model";
import type { PlayerProfile } from "@/lib/types";
import { AccountProfileTab } from "./account-profile-tab";
import { CaptainProfileTab, validSlot } from "./captain-profile-tab";
import { EditableField, HeroImage, HeroSlots, type Portrait } from "./profile-editor-shared";
import { ProfileImage, ProfileUpload, type ProfileMedia } from "./profile-media";
import { RankImage, subranks, TournamentProfileTab } from "./tournament-profile-tab";
import { useProfileAutosave } from "./use-profile-autosave";
import "./profile-editor.css";

const icons = { tournament: Gamepad2, heroes: Swords, captain: Crown, personal: UserRound, account: ShieldCheck };

type EditorProps = {
  initialTab?: ProfileTabId;
  profile: PlayerProfile;
  captainPreference: CaptainPreference;
  dreamSlots: PlatformDeadlockDreamSlot[];
  heroOptions: Portrait[];
  steamAuthStatus?: "error" | "success";
};

export function ProfileEditor(props: EditorProps) {
  const { refreshUser, status, user } = useAuth();
  useEffect(() => {
    if (status === "authenticated" && user?.id && user.has_password === undefined) {
      void refreshUser().catch(() => undefined);
    }
  }, [refreshUser, status, user?.has_password, user?.id]);

  if (status !== "authenticated" || !user || user.id !== props.profile.id) {
    return <ProfileAccessState state={status === "anonymous" ? "anonymous" : "unavailable"} />;
  }
  return <EditorWorkspace key={user.id} {...props} />;
}

function EditorWorkspace({ initialTab = "tournament", profile, captainPreference, dreamSlots, heroOptions, steamAuthStatus }: EditorProps) {
  const { t } = useI18n();
  const { updateUser } = useAuth();
  const [active, setActive] = useState(initialTab);
  const [avatar, setAvatar] = useState<ProfileMedia>({ descriptor: profile.avatarMedia, fallbackUrl: profile.avatarUrl });
  const [banner, setBanner] = useState<ProfileMedia>({ descriptor: profile.bannerMedia, fallbackUrl: profile.bannerUrl });
  const [teamAvatar, setTeamAvatar] = useState<ProfileMedia>({ descriptor: profile.teamAvatarMedia ?? null });
  const contact = (label: string) => profile.contacts.find((item) => item.label === label)?.value ?? "";
  const initialPerson = {
    nickname: profile.displayName,
    region: contact("Регион"),
    discord: contact("Discord"),
    telegram: contact("Telegram"),
    showDiscord: profile.showDiscord ?? true,
    showTelegram: profile.showTelegram ?? true,
  };
  const [savePersonal] = useState(() => {
    // PUT /me accepts a partial update. Preserve privacy choices changed in
    // other sessions by sending only fields edited since our last success.
    function payload(next: typeof initialPerson) {
      return {
        display_name: next.nickname.trim(),
        region: next.region.trim() || null,
        discord_account: next.discord.trim() || null,
        telegram_account: next.telegram.trim() || null,
        show_discord: next.showDiscord,
        show_telegram: next.showTelegram,
      };
    }
    const acknowledged: AccountProfileUpdatePayload = payload(initialPerson);
    return async (next: typeof initialPerson) => {
      const current = payload(next);
      const fields = (Object.keys(current) as (keyof typeof current)[])
        .filter((key) => current[key] !== acknowledged[key] && (key !== "display_name" || Array.from(current.display_name).length >= 2));
      if (!fields.length) return;
      const changes = Object.fromEntries(fields.map((key) => [key, current[key]]));
      // A failure can happen after commit. Include these fields on retry,
      // including when a user reverts the draft while the write is pending.
      for (const key of fields) delete acknowledged[key];
      const saved = await updateCurrentAccountProfile(profile.id, changes);
      Object.assign(acknowledged, changes);
      if (fields.includes("display_name")) updateUser(profile.id, { display_name: saved.displayName });
    };
  });
  const personal = useProfileAutosave(initialPerson, savePersonal);
  const game = useProfileAutosave<TournamentProfileUpdate>({
    rank: profile.rank,
    subrank: profile.subrank,
    hoursRange: profile.hoursRange,
    roles: profile.roles,
    heroes: profile.heroes,
    captainPreference,
  }, (next) => updateTournamentProfile(profile.id, next));
  const captain = useProfileAutosave({ teamName: profile.teamName, slots: dreamSlots },
    (next) => updateCaptainProfile(profile.id, next.teamName.trim(), next.slots));

  useEffect(() => {
    const pop = () => setActive(parseProfileTab(new URLSearchParams(location.search).get("tab")));
    window.addEventListener("popstate", pop);
    return () => window.removeEventListener("popstate", pop);
  }, []);

  function selectTab(tab: ProfileTabId) {
    if (leaving || tab === active) return;
    setActive(tab);
    const url = new URL(location.href);
    url.searchParams.set("tab", tab);
    window.history.pushState(null, "", url);
  }

  function editGame(next: TournamentProfileUpdate) {
    const valid = rankOptions.some((rank) => rank === next.rank) && subranks.includes(next.subrank)
      && playtimeOptions.some((hours) => hours === next.hoursRange);
    const rolesValid = next.roles.length && next.roles.every((role) => roleOptions.some((name) => name === role));
    game.update(next, !rolesValid ? t("profile.roleMissing") : !valid ? t("profile.gameIncomplete") : "");
  }

  const person = personal.draft;
  const nickname = person.nickname;
  const invalidNickname = Array.from(nickname.trim()).length < 2;
  const gameplay = game.draft;
  const handles = [
    { label: "Discord", field: "discord", flag: "showDiscord", Icon: DiscordIcon },
    { label: "Telegram", field: "telegram", flag: "showTelegram", Icon: Send },
  ] as const;
  const summaries = {
    tournament: [gameplay.rank, gameplay.subrank, gameplay.hoursRange].filter(Boolean).join(" · ") || t("profile.gameSummary"),
    heroes: gameplay.heroes.slice(0, 3).join(", ") || t("profile.chooseHeroes"),
    captain: captain.draft.teamName || t("profile.teamSummary", { count: captain.draft.slots.filter((slot) => slot.allowed_roles.length).length }),
    personal: nickname,
    account: t("profile.securitySummary"),
  };
  const queues = { tournament: game, captain, personal };
  const sections = profileTabs.map((id) => {
    const queue = id === "heroes" || id === "account" ? null : queues[id];
    return { id, Icon: icons[id], label: t("profile." + id), summary: summaries[id],
      invalid: (id === "personal" && invalidNickname) || queue?.status === "invalid" || queue?.status === "error" };
  });
  const saves = Object.values(queues);
  const pending = saves.some((save) => save.status === "pending");
  const saved = saves.some((save) => save.status === "saved");
  const issue = saves.some((save) => save.message);
  const unsavedNickname = invalidNickname && nickname !== profile.displayName;
  const [leaving, setLeaving] = useState(false);

  useEffect(() => {
    if (!pending && !issue && !unsavedNickname) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [pending, issue, unsavedNickname]);

  async function settleEdits() {
    const results = await Promise.all(saves.map((save) => save.settle()));
    return !unsavedNickname && results.every(Boolean);
  }

  return (
    <div className="create-workspace profile-workspace">
      <div className="workspace-fields">
        <EditorTabs label={t("dashboard.profileTabs")} sections={sections} section={active} setSection={selectTab} />
        <div className="creation-stage">
          {profileTabs.map((tab) => (
            <section id={"panel-" + tab} key={tab} role="tabpanel" aria-labelledby={"tab-" + tab} hidden={active !== tab}>
              {tab === "tournament" && <TournamentProfileTab value={gameplay} onChange={editGame} />}
              {tab === "heroes" && active === tab && <HeroSlots heroes={gameplay.heroes} options={heroOptions}
                onChange={(heroes) => editGame({ ...gameplay, heroes })} />}
              {tab === "captain" && <>
                <ProfileUpload ownerId={profile.id} kind="team-avatar" media={teamAvatar} onChange={setTeamAvatar} />
                <CaptainProfileTab value={captain.draft} options={heroOptions} onChange={(next) =>
                  captain.update(next, next.slots.every(validSlot) ? "" : t("profile.slotError"))} />
              </>}
              {tab === "personal" && <>
                <ProfileUpload ownerId={profile.id} kind="avatar" media={avatar} onChange={setAvatar} />
                <ProfileUpload ownerId={profile.id} kind="banner" media={banner} onChange={setBanner} />
                {[
                  { field: "nickname" as const, Icon: UserRound, label: t("profile.nickname"), limit: 15 },
                  { field: "region" as const, Icon: MapPin, label: t("profile.region"), limit: 40 },
                  ...handles.map((handle) => ({ ...handle, limit: 64 })),
                ].map(({ field, Icon, label, limit }) => (
                  <EditableField key={field} label={label} testId={"profile-" + field} icon={<Icon size={18} />}
                    value={person[field]}
                    limit={limit} onChange={(value) => personal.update({ ...person, [field]: value })} />
                ))}
                {invalidNickname && <div role="alert">{t("profile.nickInvalid")}</div>}
                <div>
                  <div className="creation-caption">{t("profile.visibility")}</div>
                  <div className="profile-switches">
                    {handles.map(({ label, flag }) => (
                      <button key={flag} type="button" role="switch" aria-checked={person[flag]}
                        onClick={() => personal.update({ ...person, [flag]: !person[flag] })}>
                        <span aria-hidden="true" />{label}
                      </button>
                    ))}
                  </div>
                </div>
              </>}
              {tab === "account" && active === tab && <AccountProfileTab handle={profile.handle} steamAuthStatus={steamAuthStatus}
                settleEdits={settleEdits} setLeaving={setLeaving} />}
            </section>
          ))}
          <div className="profile-save-status" role="status" data-testid="profile-save-status">
            {Object.entries(queues).map(([id, queue]) => queue.message &&
              <div key={id} role="alert" data-testid={"profile-" + id + "-validation"}>
                {t("profile." + id)} · {queue.message}
                {queue.status === "error" && <button type="button" onClick={queue.retry}>{t("common.retry")}</button>}
              </div>)}
            {pending ? t("profile.pending") : saved && !issue && !invalidNickname ? t("profile.saved") : null}
          </div>
        </div>
      </div>
      <aside aria-label={t("profile.card")}>
        <div className="creation-preview">
          <h2 className="creation-caption">{t("profile.card")}</h2>
          <div className="profile-card">
            <ProfileImage media={banner} banner />
            <div className="profile-card-name">
              <ProfileImage media={avatar} />
              <div>
                <strong>{nickname.trim() || t("profile.empty")}</strong>
                <small><MapPin size={14} aria-hidden="true" />{person.region.trim() || t("profile.empty")}</small>
              </div>
            </div>
            <div className="profile-card-stats">
              {gameplay.rank && <RankImage rank={gameplay.rank} />}
              <strong>{gameplay.rank || t("profile.empty")} {gameplay.subrank}</strong>
              <span>{gameplay.hoursRange && t("profile.hoursValue", { value: gameplay.hoursRange })}</span>
            </div>
            <div className="profile-card-roles">{gameplay.roles.map((role) => <span key={role}>{role}</span>)}</div>
            <div className="profile-card-heroes">
              {[0, 1, 2].map((index) => {
                const hero = gameplay.heroes[index];
                return <div key={index}>{hero && <><HeroImage name={hero} options={heroOptions} /><span>{hero}</span></>}</div>;
              })}
            </div>
            {handles.map(({ label, field, flag }) => (
              <ProfileContact key={field} contact={{ label, value: person[flag] ? person[field] : "" }} />
            ))}
          </div>
        </div>
      </aside>
    </div>
  );
}
