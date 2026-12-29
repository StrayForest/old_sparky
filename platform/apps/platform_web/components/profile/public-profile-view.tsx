"use client";

import { CopyButton } from "@/components/editor/copy-button";
import {
  Send,
  LockKeyhole,
  MapPin,
  UserRound
} from "lucide-react";
import { DiscordIcon, SteamIcon } from "@/components/icons/brand-icons";
import { useI18n } from "@/components/i18n-provider";
import { CspImage } from "@/components/media/csp-image";
import { DeadlockHeroImage } from "@/components/media/deadlock-hero-image";
import { PreparedMedia } from "@/components/media/prepared-media";
import {
  deadlockRankIconPath,
  deadlockRankPlaceholderPath
} from "@/lib/deadlock";
import type { ContactField, PlayerProfile } from "@/lib/types";

export function PublicProfileView({ heroOptions = [], profile }: { profile: PlayerProfile; heroOptions?: Array<{ name: string; imageUrl: string | null; imageCandidates?: string[] }> }) {
  const { t } = useI18n();
  return (
    <div className="public-profile-view">
      <section className="panel public-profile-summary">
          <PreparedMedia
            alt=""
            className="public-profile-banner"
            descriptor={profile.bannerMedia}
            fallbackUrl={profile.bannerUrl}
            sizes="(max-width: 820px) 100vw, 1200px"
          />
          <div className="public-profile-identity">
            <div className={profile.avatarUrl || profile.avatarMedia?.status === "ready" ? "public-profile-avatar has-image" : "public-profile-avatar profile-avatar-empty"}>
              {profile.avatarUrl || profile.avatarMedia?.status === "ready" ? (
                <PreparedMedia
                  alt=""
                  descriptor={profile.avatarMedia}
                  fallbackUrl={profile.avatarUrl}
                  height={112}
                  sizes="112px"
                  width={112}
                />
              ) : <UserRound aria-hidden="true" />}
            </div>
            <div className="public-profile-name-wrap">
              <span>Участник турнира</span>
              <h2>{profile.displayName}</h2>
              {profile.teamName ? <p>{profile.teamName}</p> : null}
            </div>
          </div>
      </section>

      {profile.gameplayFrozen ? (
        <p className="public-profile-frozen" data-testid="gameplay-frozen">
          <LockKeyhole size={17} aria-hidden="true" />
          <span><strong>{t("tournament.gameplayFrozen")}</strong>{" "}{t("tournament.gameplayFrozenWhen")}</span>
        </p>
      ) : null}
      <div className="public-profile-grid">
        <section className="panel public-profile-section public-profile-overview">
          <div className="public-profile-rank-column">
            <ProfileRank rank={profile.rank} subrank={profile.subrank} />
          </div>
          <div className="public-profile-details">
            <ProfileStat label="Часов в игре" value={profile.hoursRange} />
            <div className="public-profile-block">
              <span className="public-profile-label">Роли</span>
              <div className="public-profile-pills">
                {profile.roles.length ? profile.roles.map((role) => <span key={role}>{role}</span>) : <span>Не указаны</span>}
              </div>
            </div>
            <div className="public-profile-block">
              <span className="public-profile-label">Пул героев</span>
              <div className="public-profile-heroes">
                {profile.heroes.length ? profile.heroes.slice(0, 3).map((hero) => (
                  <div className="hero-card public-profile-hero" key={hero}>
                    <DeadlockHeroImage
                      alt=""
                      className="hero-card-image"
                      fill
                      heroName={hero}
                      imageUrl={heroOptions.find((option) => option.name === hero)?.imageUrl}
                      imageCandidates={heroOptions.find((option) => option.name === hero)?.imageCandidates}
                      sizes="96px"
                    />
                    <span>{hero}</span>
                  </div>
                )) : <span className="public-profile-empty">Герои не выбраны</span>}
              </div>
            </div>
          </div>
        </section>

        <section className="panel public-profile-section public-profile-contact-section">
          <div className="public-profile-contacts">
            {profile.contacts.map((contact) => (
              <ProfileContact contact={contact} key={contact.label} />
            ))}
          </div>
        </section>
      </div>
    </div>
  );
}

function ProfileRank({ rank, subrank }: { rank: string; subrank: string }) {
  const rankLabel = [rank, subrank].filter(Boolean).join(" ") || "Не указано";
  return (
    <div className="public-profile-rank">
      {rank ? (
        <CspImage
          alt=""
          height={76}
          onError={(event) => {
            event.currentTarget.onerror = null;
            event.currentTarget.src = deadlockRankPlaceholderPath;
          }}
          src={deadlockRankIconPath(rank)}
          width={76}
        />
      ) : null}
      <strong>{rankLabel}</strong>
    </div>
  );
}

function ProfileStat({ label, value }: { label: string; value: string }) {
  return (
    <div className="public-profile-stat">
      <small>{label}</small>
      <strong>{value || "Не указано"}</strong>
    </div>
  );
}

export function ProfileContact({ contact }: { contact: ContactField }) {
  const { t } = useI18n();
  const rawValue = contact.value.trim();
  const value = rawValue || t("profile.empty");
  const icon = contactIcon(contact.label);
  return (
    <div className="public-profile-contact">
      <span className="public-profile-contact-icon" aria-hidden="true">{icon}</span>
      <div>
        <small>{contact.label}</small>
        <span>{value}</span>
      </div>
      {rawValue && <CopyButton className="public-profile-copy-button" value={rawValue}
        label={t("profile.copy", { label: contact.label })}
        copiedLabel={t("profile.copied", { label: contact.label })} />}
    </div>
  );
}

function contactIcon(label: string) {
  if (label === "Discord") {
    return <DiscordIcon size={18} />;
  }
  if (label === "Telegram") return <Send size={18} />;
  if (label === "Steam ID") {
    return <SteamIcon size={18} />;
  }
  return <MapPin size={18} />;
}
