import { useEffect, useRef, useState } from "react";
import { Trash2, Upload, UserRound, X } from "lucide-react";
import { useAuth } from "@/components/auth/auth-provider";
import { useI18n } from "@/components/i18n-provider";
import { PreparedMedia } from "@/components/media/prepared-media";
import {
  deleteCurrentProfileMedia, profileMutationMessage, uploadCurrentProfileMedia, waitForOwnedMedia,
  type ProfileMediaKind,
} from "@/lib/platform-api";
import type { PlatformMediaDescriptor } from "@/lib/platform-types";

export type ProfileMedia = {
  descriptor: PlatformMediaDescriptor | null;
  fallbackUrl?: string | null;
  removed?: boolean;
};

export function ProfileImage({ media, banner = false }: { media: ProfileMedia; banner?: boolean }) {
  const artwork = banner && !media.removed && !media.descriptor && !media.fallbackUrl;
  return (
    <div className={banner ? "profile-cover" : "profile-photo"} data-artwork={artwork || undefined}>
      {media.descriptor?.status === "ready" || media.fallbackUrl
        ? <PreparedMedia alt="" {...media} sizes={banner ? "520px" : "96px"} />
        : !banner && <UserRound aria-hidden="true" size={32} />}
    </div>
  );
}

export function ProfileUpload({ ownerId, kind, media, onChange }: {
  ownerId: string;
  kind: ProfileMediaKind;
  media: ProfileMedia;
  onChange: (media: ProfileMedia) => void;
}) {
  const { t } = useI18n();
  const { updateUser } = useAuth();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const banner = kind === "banner";
  const label = t(banner ? "profile.background" : kind === "avatar" ? "profile.avatarTitle" : "profile.teamAvatar");

  async function change(file?: File) {
    if (busy) return;
    if (file && !["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
      setError(t("profile.mediaUnsupported"));
      return;
    }
    if (file && file.size > 5 * 1024 * 1024) {
      setError(t("profile.mediaTooLarge"));
      return;
    }
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    try {
      let descriptor: PlatformMediaDescriptor | null = null;
      if (file) {
        const accepted = await uploadCurrentProfileMedia(ownerId, kind, file);
        if (controller.signal.aborted) return;
        descriptor = await waitForOwnedMedia(accepted.asset_id, { signal: controller.signal });
        if (descriptor.status !== "ready") {
          if (!controller.signal.aborted) setError(t("profile.mediaError"));
          return;
        }
      } else {
        await deleteCurrentProfileMedia(ownerId, kind);
      }
      if (controller.signal.aborted) return;
      onChange({ descriptor, removed: !file });
      if (kind === "avatar") updateUser(ownerId, { avatar_media: descriptor, avatar_url: null });
    } catch (reason) {
      if (!controller.signal.aborted) setError(profileMutationMessage(reason, "profile.mediaError"));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const removable = media.descriptor || media.fallbackUrl || (banner && !media.removed);
  return (
    <div aria-busy={busy}>
      <div className="profile-media">
        <div className="profile-thumb">
          <ProfileImage media={media} banner={banner} />
          {banner && removable && <button className="profile-clear" type="button" disabled={busy}
            aria-label={t("profile.clearBanner")} onClick={() => void change()}>
            <X size={14} aria-hidden="true" />
          </button>}
        </div>
        <div>
          <strong>{label}</strong>
          <small>{busy ? t("profile.mediaProcessing") : t(banner ? "profile.backgroundHint" : "profile.avatarHint")}</small>
        </div>
        <div className="profile-media-actions">
          <label className="profile-upload">
            <Upload size={17} aria-hidden="true" />{t("profile.uploadAction")}
            <input type="file" aria-label={t("profile.upload", { label })} disabled={busy}
              data-testid={"profile-" + kind + "-input"} accept="image/jpeg,image/png,image/webp"
              onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) void change(file);
                event.target.value = "";
              }} />
          </label>
          {removable && <button type="button" disabled={busy}
            aria-label={t("profile.remove", { label })} onClick={() => void change()}>
            <Trash2 size={17} aria-hidden="true" />
          </button>}
        </div>
      </div>
      {error && <div role="alert">{error}</div>}
    </div>
  );
}
