import { useEffect, useRef, useState } from "react";
import { Camera, ImageIcon, Trash2, UserRound } from "lucide-react";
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
};

export function ProfileImage({ media, banner = false }: { media: ProfileMedia; banner?: boolean }) {
  const Placeholder = banner ? ImageIcon : UserRound;
  return (
    <div className={banner ? "profile-cover" : "profile-photo"}>
      {media.descriptor?.status === "ready" || media.fallbackUrl
        ? <PreparedMedia alt="" {...media} sizes={banner ? "520px" : "96px"} />
        : <Placeholder aria-hidden="true" size={32} />}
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
      onChange({ descriptor });
      if (kind === "avatar") updateUser(ownerId, { avatar_media: descriptor, avatar_url: null });
    } catch (reason) {
      if (!controller.signal.aborted) setError(profileMutationMessage(reason, "profile.mediaError"));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return (
    <div aria-busy={busy}>
      <div className="creation-caption">{label}{banner && <small>{t("profile.backgroundHint")}</small>}</div>
      <div className={banner ? "profile-media banner" : "profile-media"}>
        <label className="profile-upload">
          <ProfileImage media={media} banner={banner} />
          <Camera aria-hidden="true" size={20} />
          <input type="file" aria-label={t("profile.upload", { label })} disabled={busy}
            data-testid={"profile-" + kind + "-input"} accept="image/jpeg,image/png,image/webp"
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void change(file);
              event.target.value = "";
            }} />
        </label>
        <small>{busy ? t("profile.mediaProcessing") : t("profile.avatarHint")}</small>
        {(media.descriptor || media.fallbackUrl) && <button type="button" disabled={busy}
          aria-label={t("profile.remove", { label })} onClick={() => void change()}>
          <Trash2 size={17} aria-hidden="true" />
        </button>}
      </div>
      {error && <div role="alert">{error}</div>}
    </div>
  );
}
