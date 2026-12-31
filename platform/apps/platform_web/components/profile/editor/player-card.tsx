import Link from "next/link";
import { MapPin } from "lucide-react";
import { CopyButton } from "@/components/editor/copy-button";
import { DiscordIcon, TelegramIcon } from "@/components/icons/brand-icons";
import { roleOptions } from "@/lib/deadlock";
import { translate as t } from "@/lib/i18n";
import type { PlayerProfile } from "@/lib/types";
import { HeroImage, RoleIcon, type Portrait } from "./profile-editor-shared";
import { ProfileImage, type ProfileMedia } from "./profile-media";
import { RankImage } from "./tournament-profile-tab";
import "./profile-editor.css";

export const handles = [
  { label: "Discord", field: "discord", flag: "showDiscord", Icon: DiscordIcon },
  { label: "Telegram", field: "telegram", flag: "showTelegram", Icon: TelegramIcon },
] as const;
export function playerIdentity(profile: PlayerProfile) {
  const contact = (label: string) => profile.contacts.find((item) => item.label === label)?.value ?? "";
  return {
    nickname: profile.displayName,
    region: contact(t("profile.region")),
    discord: contact("Discord"),
    telegram: contact("Telegram"),
    showDiscord: profile.showDiscord ?? true,
    showTelegram: profile.showTelegram ?? true,
  };
}

export function ProfileCard({ profile, href }: { profile: PlayerProfile; href?: string }) {
  return <PlayerCard person={playerIdentity(profile)} gameplay={profile} heroOptions={profile.heroPool}
    avatar={{ descriptor: profile.avatarMedia, fallbackUrl: profile.avatarUrl }}
    banner={{ descriptor: profile.bannerMedia, fallbackUrl: profile.bannerUrl, removed: profile.bannerRemoved }}
    href={href} />;
}

export function PlayerCard({ avatar, banner, person, gameplay, heroOptions, href }: {
  avatar: ProfileMedia;
  banner: ProfileMedia;
  person: ReturnType<typeof playerIdentity>;
  gameplay: Pick<PlayerProfile, "rank" | "subrank" | "hoursRange" | "roles" | "heroes">;
  heroOptions: Portrait[];
  href?: string;
}) {
  const name = person.nickname.trim() || t("profile.empty");
  return (
    <div className="profile-card">
      <div className="profile-card-name">
        <ProfileImage media={banner} banner />
        <ProfileImage media={avatar} />
        <div>
          <strong>{href ? <Link href={href} prefetch={false}>{name}</Link> : name}</strong>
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
  );
}
