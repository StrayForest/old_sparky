"use client";

import { useEffect, useState } from "react";
import { BookOpen, Crown, Gamepad2, MapPin, ShieldCheck, Swords, UserRound } from "lucide-react";
import { useAuth } from "@/components/auth/auth-provider";
import { EditorTabs } from "@/components/editor/editor-tabs";
import { useI18n } from "@/components/i18n-provider";
import { DiscordIcon, TelegramIcon } from "@/components/icons/brand-icons";
import { ProfileAccessState } from "@/components/profile/profile-access-state";
import { CopyButton } from "@/components/editor/copy-button";
import { playtimeOptions, rankOptions, roleOptions } from "@/lib/deadlock";
import { updateCurrentAccountProfile, type AccountProfileUpdatePayload } from "@/lib/platform-api";
import type { PlatformDeadlockDreamSlot } from "@/lib/platform-types";
import { updateCaptainProfile, updateTournamentProfile, type TournamentProfileUpdate } from "@/lib/profile-api";
import { parseProfileTab, profileTabs, type CaptainPreference, type ProfileTabId } from "@/lib/profile-model";
import type { PlayerProfile } from "@/lib/types";
import { AccountProfileTab } from "./account-profile-tab";
import { CaptainProfileTab, validSlot } from "./captain-profile-tab";
import { InstructionsProfileTab } from "./instructions-profile-tab";
import { EditableField, HeroImage, HeroSlots, RoleIcon, type Portrait } from "./profile-editor-shared";
import { ProfileImage, ProfileUpload, type ProfileMedia } from "./profile-media";
import { RankImage, subranks, TournamentProfileTab } from "./tournament-profile-tab";
import { useProfileAutosave } from "./use-profile-autosave";
import "./profile-editor.css";

const icons = { tournament: Gamepad2, heroes: Swords, captain: Crown, personal: UserRound, account: ShieldCheck, instructions: BookOpen };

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
  const [banner, setBanner] = useState<ProfileMedia>({ descriptor: profile.bannerMedia, fallbackUrl: profile.bannerUrl, removed: profile.bannerRemoved });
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
    // PUT /me accepts a partial update. Leave unrelated contact settings alone.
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
      // A pending visibility toggle may have returned to its acknowledged
      // value. Still bind a private handle to false on every attempt.
      if (fields.includes("discord_account") && !current.show_discord) changes.show_discord = false;
      if (fields.includes("telegram_account") && !current.show_telegram) changes.show_telegram = false;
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

  const [preview, setPreview] = useState<Partial<typeof initialPerson & { teamName: string }>>({});
  const hasPreview = Object.keys(preview).length > 0;
  const person = { ...personal.draft, ...preview };
  const nickname = person.nickname;
  const invalidNickname = Array.from(nickname.trim()).length < 2;
  const gameplay = game.draft;
  const handles = [
    { label: "Discord", field: "discord", flag: "showDiscord", Icon: DiscordIcon },
    { label: "Telegram", field: "telegram", flag: "showTelegram", Icon: TelegramIcon },
  ] as const;

  function confirmPersonal(field: "nickname" | "region" | "discord" | "telegram", value: string, click?: MouseEvent) {
    const next = { ...personal.draft, [field]: value };
    const contact = handles.find((item) => item.field === field);
    if (contact && click?.target instanceof Element &&
        click.target.closest("button")?.dataset.visibility === field) {
      // Consume this switch activation in the same snapshot. Sending the
      // handle first would publish it before the hide request could succeed.
      click.preventDefault();
      next[contact.flag] = !next[contact.flag];
    }
    personal.update(next, "", true);
  }
  const summaries = {
    tournament: [gameplay.rank, gameplay.subrank, gameplay.hoursRange].filter(Boolean).join(" · ") || t("profile.gameSummary"),
    heroes: gameplay.heroes.slice(0, 3).join(", ") || t("profile.chooseHeroes"),
    captain: (preview.teamName ?? captain.draft.teamName) || t("profile.teamSummary", { count: captain.draft.slots.filter((slot) => slot.allowed_roles.length).length }),
    personal: nickname,
    account: t("profile.securitySummary"),
    instructions: t("profile.instructionsSummary"),
  };
  const queues = { tournament: game, captain, personal };
  const sections = profileTabs.map((id) => {
    const queue = id === "heroes" || id === "account" || id === "instructions" ? null : queues[id];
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
    if (!pending && !issue && !unsavedNickname && !hasPreview) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [pending, issue, unsavedNickname, hasPreview]);

  async function settleEdits() {
    const results = await Promise.all(saves.map((save) => save.settle()));
    return !hasPreview && !unsavedNickname && results.every(Boolean);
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
                <CaptainProfileTab value={captain.draft} options={heroOptions}
                  onPreview={(teamName) => setPreview(teamName === null ? {} : { teamName })}
                  onChange={(next) => captain.update(next, next.slots.every(validSlot) ? "" : t("profile.slotError"),
                    next.teamName !== captain.draft.teamName)} />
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
                    value={personal.draft[field]} limit={limit}
                    onPreview={(value) => setPreview(value === null ? {} : { [field]: value })}
                    onChange={(value, click) => confirmPersonal(field, value, click)} />
                ))}
                {invalidNickname && <div role="alert">{t("profile.nickInvalid")}</div>}
                <div>
                  <div className="creation-caption">{t("profile.visibility")}</div>
                  <div className="profile-switches">
                    {handles.map(({ label, field, flag, Icon }) => (
                      <button key={flag} type="button" role="switch" data-visibility={field} aria-checked={person[flag]}
                        onClick={(event) => {
                          if (!event.defaultPrevented) personal.update({ ...personal.draft, [flag]: !personal.draft[flag] });
                        }}>
                        <Icon size={19} aria-hidden="true" />{label}<span aria-hidden="true" />
                      </button>
                    ))}
                  </div>
                </div>
              </>}
              {tab === "account" && active === tab && <AccountProfileTab handle={profile.handle} steamAuthStatus={steamAuthStatus}
                settleEdits={settleEdits} setLeaving={setLeaving} />}
              {tab === "instructions" && <InstructionsProfileTab onSelect={selectTab} />}
            </section>
          ))}
          <div className="profile-save-status" role="status" data-testid="profile-save-status">
            {Object.entries(queues).map(([id, queue]) => queue.message &&
              <div key={id} role="alert" data-testid={"profile-" + id + "-validation"}>
                {t("profile." + id)} · {queue.message}
                {queue.status === "error" && <button type="button" onClick={queue.retry}>{t("common.retry")}</button>}
              </div>)}
            {pending ? t("profile.pending") : saved && !issue && !invalidNickname && !hasPreview ? t("profile.saved") : null}
          </div>
        </div>
      </div>
      <aside aria-label={t("profile.card")}>
        <div className="creation-preview">
          <h2 className="creation-caption">{t("profile.card")}</h2>
          <div className="profile-card">
            <div className="profile-card-name">
              <ProfileImage media={banner} banner />
              <ProfileImage media={avatar} />
              <div>
                <strong>{nickname.trim() || t("profile.empty")}</strong>
                <small><MapPin size={14} aria-hidden="true" />{person.region.trim() || t("profile.regionEmpty")}</small>
              </div>
            </div>
            <div className="profile-card-stats">
              {gameplay.rank && <RankImage rank={gameplay.rank} />}
              <div><small>{t("profile.rank")}</small><strong>{gameplay.rank || t("profile.empty")} {gameplay.subrank}</strong></div>
              <div><small>{t("profile.hours")}</small><strong>{gameplay.hoursRange || t("profile.empty")}</strong></div>
            </div>
            <div className="profile-card-roles">
              {roleOptions.filter((role) => gameplay.roles.includes(role)).map((role) => (
                <span key={role}><RoleIcon role={role} size={15} />{role}</span>
              ))}
              {!gameplay.roles.length && t("profile.rolesEmpty")}
            </div>
            <div className="profile-card-heroes">
              {[0, 1, 2].map((index) => {
                const hero = gameplay.heroes[index];
                return <div key={index}>{hero && <><HeroImage name={hero} options={heroOptions} /><span>{hero}</span></>}</div>;
              })}
            </div>
            <div className="profile-card-contacts">
              {handles.map(({ label, field, flag, Icon }) => {
                const value = person[flag] ? person[field].trim() : "";
                return (
                  <div key={field} role="group" aria-label={label}>
                    <Icon size={19} aria-hidden="true" />
                    {value ? <CopyButton value={value} showValue label={t("profile.copy", { label })}
                      copiedLabel={t("profile.copied", { label })} /> : <span>{t("profile.contactEmpty")}</span>}
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      </aside>
    </div>
  );
}
