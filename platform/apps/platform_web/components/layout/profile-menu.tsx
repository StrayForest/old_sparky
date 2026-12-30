"use client";

import { Headphones, LogOut, Trophy, UserRound } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useLayoutEffect, useRef, useState, useTransition } from "react";
import { useAuth } from "@/components/auth/auth-provider";
import { useI18n } from "@/components/i18n-provider";
import { PreparedMedia } from "@/components/media/prepared-media";
import { platformApiRequest } from "@/lib/platform-api";
import type { PlatformUser } from "@/lib/platform-types";

const links = [
  { href: "/profile/me", label: "header.playerProfile", Icon: UserRound },
  { href: "/tournaments/new", label: "header.createTournament", Icon: Trophy },
  { href: "/info#support", label: "info.supportTitle", Icon: Headphones },
];

export function ProfileMenu({ user }: { user: PlatformUser }) {
  const { clearUser, logoutGuard } = useAuth();
  const { t } = useI18n();
  const router = useRouter();
  const container = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [failure, setFailure] = useState<"unsaved" | "logout" | null>(null);
  const [loggingOut, startLogout] = useTransition();
  const initialFocus = useRef(0);

  function items() {
    return Array.from(container.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
  }

  useLayoutEffect(() => {
    if (open) items().at(initialFocus.current)?.focus({ preventScroll: true });
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function dismiss(event: Event) {
      if (!container.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("focusin", dismiss);
    };
  }, [open]);

  function show(index: number) {
    initialFocus.current = index;
    setFailure(null);
    setOpen(true);
  }

  function logout(immediate = false) {
    if (loggingOut) return;
    setFailure(null);
    const guard = logoutGuard.current;
    guard?.setLeaving(true);
    startLogout(async () => {
      let timeout: ReturnType<typeof setTimeout> | undefined;
      try {
        if (guard && !immediate) {
          const saved = await Promise.race([
            guard.settleEdits(),
            new Promise<boolean>((resolve) => { timeout = setTimeout(() => resolve(false), 8000); }),
          ]);
          if (!container.current || logoutGuard.current?.setLeaving !== guard.setLeaving) return;
          if (!saved) {
            setFailure("unsaved");
            return;
          }
        }
        await platformApiRequest<void>("/auth/logout", { method: "POST" });
        if (!container.current) return;
        clearUser();
        router.replace("/");
        router.refresh();
      } catch {
        setFailure("logout");
      } finally {
        clearTimeout(timeout);
        guard?.setLeaving(false);
      }
    });
  }

  return (
    <div className="profile-menu-anchor" ref={container} onKeyDown={(event) => {
      if (event.key === "Escape" && open) {
        event.preventDefault();
        setOpen(false);
        trigger.current?.focus();
      } else if (event.key === "Tab") {
        setOpen(false);
      } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        event.preventDefault();
        const last = event.key === "ArrowUp" || event.key === "End";
        if (!open) return show(last ? -1 : 0);
        const options = items();
        const index = options.indexOf(event.target as HTMLElement);
        const next = event.key === "Home" ? 0 : event.key === "End" ? -1 : (index + (last ? -1 : 1)) % options.length;
        options.at(next)?.focus();
      } else if (event.key === " " && event.target instanceof HTMLAnchorElement) {
        event.preventDefault();
        event.target.click();
      }
    }}>
      <button ref={trigger} id="profile-toggle" type="button" aria-label={t("header.profileMenu")}
        aria-haspopup="menu" aria-expanded={open} aria-controls="profile-menu"
        onClick={() => open ? setOpen(false) : show(0)}>
        <span className="header-profile-avatar" aria-hidden="true">
          {user.avatar_media || user.avatar_url ? (
            <PreparedMedia alt="" className="header-profile-avatar-image" descriptor={user.avatar_media}
              fallbackUrl={user.avatar_url} height={42} sizes="42px" priority width={42} />
          ) : <UserRound size={24} />}
        </span>
      </button>
      <div id="profile-menu" role="menu" aria-label={t("header.account")} hidden={!open}>
        {links.map(({ href, label, Icon }) => (
          <Link key={href} href={href} prefetch={false} role="menuitem" tabIndex={-1} onClick={() => setOpen(false)}>
            <Icon size={19} aria-hidden="true" />{t(label)}
          </Link>
        ))}
        <div className="exit-item" role="none">
          <button type="button" role="menuitem" tabIndex={-1} data-testid="profile-logout-button"
            aria-disabled={loggingOut} onClick={() => logout()}>
            <LogOut size={19} aria-hidden="true" />{t(loggingOut ? "profile.loggingOut" : "profile.logout")}
          </button>
          {failure && <div role="alert">{t(failure === "unsaved" ? "profile.logoutUnsaved" : "profile.logoutFailed")}</div>}
          {failure === "unsaved" && <button type="button" role="menuitem" tabIndex={-1}
            onClick={() => logout(true)}>{t("profile.logoutAnyway")}</button>}
        </div>
      </div>
    </div>
  );
}
