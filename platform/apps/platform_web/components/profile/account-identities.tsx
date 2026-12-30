"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { KeyRound, Mail } from "lucide-react";
import { useAuth } from "@/components/auth/auth-provider";
import { useAuthSecurityConfig } from "@/components/auth/use-auth-security-config";
import { SteamIcon } from "@/components/icons/brand-icons";
import { useResendCooldown } from "@/components/auth/use-resend-cooldown";
import { useI18n } from "@/components/i18n-provider";
import { steamCompletionPath } from "@/lib/auth-navigation";
import {
  PlatformApiError,
  platformApiMessage,
  platformApiRequest
} from "@/lib/platform-api";
import type { PlatformUser } from "@/lib/platform-types";

type AcceptedResponse = {
  accepted: boolean;
  retry_after_seconds?: number;
};

type SteamAuthStartResponse = {
  authorization_url: string;
  expires_at: string;
};

type EmailFlowMode = "link" | "change";
type EmailStep = "idle" | "password" | "code";

function normalizeEmail(value: string) {
  return value.trim().toLowerCase();
}

function isSimpleValidEmail(value: string) {
  return value.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/u.test(value);
}

export function SecurityLine({ icon, title, value, action, children }: {
  icon: ReactNode;
  title: string;
  value: string;
  action: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="security-line">
      <div className="security-summary">
        {icon}
        <div><strong>{title}</strong><small>{value}</small></div>
        {action}
      </div>
      {children}
    </div>
  );
}

export function AccountEmailIdentity({
  email,
  hasPassword,
  onLinked,
}: {
  email: string | null;
  hasPassword: boolean;
  onLinked: (user: PlatformUser) => void;
}) {
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const [emailStep, setEmailStep] = useState<EmailStep>("idle");
  const [candidateEmail, setCandidateEmail] = useState(email ?? "");
  const [code, setCode] = useState("");
  const [message, setMessage] = useState("");
  const [emailTouched, setEmailTouched] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isResending, setIsResending] = useState(false);
  const lastEmailRef = useRef(email);
  const resendCooldown = useResendCooldown();

  const currentEmail = normalizeEmail(email ?? "");
  const normalizedCandidateEmail = normalizeEmail(candidateEmail);
  const emailMode: EmailFlowMode = currentEmail ? "change" : "link";
  const emailChanged = normalizedCandidateEmail !== currentEmail;
  const emailIsValid = isSimpleValidEmail(normalizedCandidateEmail);
  const validationMessage = emailTouched && emailChanged && !emailIsValid
    ? t("profile.emailInvalid")
    : "";

  const resetEmailDraft = useCallback(() => {
    setExpanded(false);
    setCandidateEmail(email ?? "");
    setEmailStep("idle");
    setCode("");
    setMessage("");
    setEmailTouched(false);
  }, [email]);

  useEffect(() => {
    if (lastEmailRef.current === email) {
      return;
    }
    lastEmailRef.current = email;
    resetEmailDraft();
  }, [email, resetEmailDraft]);

  const requestEmailCode = useCallback(async (submittedCurrentPassword = "") => {
    if (!emailIsValid || isSubmitting) {
      setEmailTouched(true);
      setMessage(t("profile.emailInvalid"));
      return;
    }
    if (emailMode === "change" && !submittedCurrentPassword) {
      setMessage(t("profile.confirmCurrentPasswordRequired"));
      return;
    }

    setIsSubmitting(true);
    setMessage("");
    const endpoint = emailMode === "change" ? "/auth/email-change/request" : "/auth/email-link/request";
    try {
      const response = await platformApiRequest<AcceptedResponse>(endpoint, {
        method: "POST",
        body: JSON.stringify(
          emailMode === "change"
            ? { email: normalizedCandidateEmail, current_password: submittedCurrentPassword }
            : { email: normalizedCandidateEmail }
        )
      });
      setCandidateEmail(normalizedCandidateEmail);
      setCode("");
      setEmailStep("code");
      resendCooldown.start(response.retry_after_seconds ?? 60);
    } catch (error) {
      setMessage(platformApiMessage(error, t("profile.emailLinkSendFailed")));
    } finally {
      setIsSubmitting(false);
    }
  }, [emailIsValid, emailMode, isSubmitting, normalizedCandidateEmail, resendCooldown, t]);

  const beginEmailSave = useCallback(async () => {
    if (!emailChanged || isSubmitting) {
      return;
    }
    setEmailTouched(true);
    if (!emailIsValid) {
      setMessage(t("profile.emailInvalid"));
      return;
    }
    if (emailMode === "change") {
      if (!hasPassword) {
        setMessage(t("profile.emailRequiresPassword"));
        return;
      }
      setCode("");
      setMessage("");
      setEmailStep("password");
      return;
    }
    await requestEmailCode();
  }, [emailChanged, emailIsValid, emailMode, hasPassword, isSubmitting, requestEmailCode, t]);

  async function resendEmailCode() {
    if (isResending || resendCooldown.isCoolingDown) {
      return;
    }
    setIsResending(true);
    setMessage("");
    const endpoint = emailMode === "change" ? "/auth/email-change/resend" : "/auth/email-link/resend";
    try {
      const response = await platformApiRequest<AcceptedResponse>(endpoint, {
        method: "POST",
        body: JSON.stringify({ email: normalizedCandidateEmail })
      });
      setCode("");
      resendCooldown.start(response.retry_after_seconds ?? 60);
    } catch (error) {
      if (error instanceof PlatformApiError && error.status === 429 && error.retryAfterSeconds) {
        resendCooldown.start(error.retryAfterSeconds);
      } else {
        setMessage(platformApiMessage(error, t("profile.emailLinkResendFailed")));
      }
    } finally {
      setIsResending(false);
    }
  }

  async function confirmEmailCode() {
    if (!/^\d{6}$/u.test(code) || isSubmitting) {
      setMessage(t("profile.emailLinkCodeRequired"));
      return;
    }
    setIsSubmitting(true);
    setMessage("");
    const endpoint = emailMode === "change" ? "/auth/email-change/confirm" : "/auth/email-link/confirm";
    try {
      const updatedUser = await platformApiRequest<PlatformUser>(endpoint, {
        method: "POST",
        body: JSON.stringify({ email: normalizedCandidateEmail, code })
      });
      setCandidateEmail(updatedUser.email ?? normalizedCandidateEmail);
      setEmailTouched(false);
      onLinked(updatedUser);
      setEmailStep("idle");
      setCode("");
      setMessage("");
    } catch (error) {
      setMessage(platformApiMessage(error, t("profile.emailLinkCodeInvalid")));
    } finally {
      setIsSubmitting(false);
    }
  }

  const busy = isSubmitting || isResending;
  return (
    <SecurityLine icon={<Mail size={20} aria-hidden="true" />} title={t("profile.emailTitle")}
      value={email || t("profile.emailMissing")} action={
        <button type="button" disabled={busy} aria-expanded={expanded} data-testid="profile-edit-email"
          aria-label={t(expanded ? "common.cancel" : email ? "profile.emailLinkChange" : "profile.emailLinkAction")}
          onClick={() => expanded ? resetEmailDraft() : setExpanded(true)}>
          {t(expanded ? "common.cancel" : email ? "common.edit" : "profile.link")}
        </button>
      }>
      {expanded && emailStep === "idle" && (
        <form method="post" noValidate onSubmit={(event) => {
          event.preventDefault();
          void beginEmailSave();
        }}>
          <label>
            <span>{t("profile.email")}</span>
            <input autoFocus aria-invalid={emailTouched && emailChanged && !emailIsValid}
              autoComplete="email" data-testid="profile-account-email" maxLength={254}
              disabled={busy} onBlur={() => setEmailTouched(true)}
              onChange={(event) => { setCandidateEmail(event.target.value); setMessage(""); }}
              placeholder={t("profile.emailPlaceholder")} type="email" value={candidateEmail} />
          </label>
          <button type="submit" data-testid="profile-confirm-email" disabled={!emailChanged || busy}>
            {t(emailMode === "change" ? "profile.emailLinkChange" : "profile.emailLinkAction")}
          </button>
        </form>
      )}
      {emailStep === "password" && (
        <form aria-label={t("profile.emailPasswordTitle")} autoComplete="on"
          id="account-email-change-password-form" method="post" name="account-email-change-password-form"
          onSubmit={(event) => {
            event.preventDefault();
            const formData = new FormData(event.currentTarget);
            void requestEmailCode(String(formData.get("current_password") ?? ""));
          }}>
          <input autoComplete="username" className="sr-only" defaultValue={currentEmail}
            id="email-change-username" name="username" tabIndex={-1} type="email" />
          <label htmlFor="email-change-current-password">
            <span>{t("profile.currentPassword")}</span>
            <span className="account-input-wrap">
              <KeyRound aria-hidden="true" size={18} />
              <input autoComplete="current-password" autoFocus id="email-change-current-password"
                maxLength={128} name="current_password" onInput={() => setMessage("")}
                disabled={busy} required type="password" />
            </span>
          </label>
          <button disabled={busy} type="submit">
            {t(busy ? "profile.emailLinkChecking" : "profile.continue")}
          </button>
        </form>
      )}
      {emailStep === "code" && (
        <form aria-label={t("profile.emailCodeTitle")} method="post" onSubmit={(event) => {
          event.preventDefault();
          void confirmEmailCode();
        }}>
          <small>{t("profile.emailLinkSent", { email: normalizedCandidateEmail })}</small>
          <label>
            <span>{t("auth.verificationCode")}</span>
            <input autoComplete="one-time-code" autoFocus disabled={busy}
              inputMode="numeric" maxLength={6} pattern="[0-9]{6}" required
              onChange={(event) => {
                setCode(event.target.value.replace(/\D/gu, "").slice(0, 6));
                setMessage("");
              }}
              value={code} />
          </label>
          <div className="security-actions">
            <button disabled={busy || resendCooldown.isCoolingDown}
              onClick={() => void resendEmailCode()} type="button">
              {isResending ? t("auth.verificationResending")
                : resendCooldown.isCoolingDown
                  ? t("auth.verificationResendCountdown", { seconds: resendCooldown.secondsRemaining })
                  : t("auth.verificationSendAgain")}
            </button>
            <button disabled={code.length !== 6 || busy} type="submit">
              {t(isSubmitting ? "profile.emailLinkChecking" : "profile.confirm")}
            </button>
          </div>
        </form>
      )}
      {(message || validationMessage) && <span role="alert">{message || validationMessage}</span>}
    </SecurityLine>
  );
}

export function AccountSteamIdentity({
  canUnlinkSteam,
  steamAuthStatus,
  steamId,
  steamLinked
}: {
  canUnlinkSteam: boolean;
  steamAuthStatus?: "error" | "success";
  steamId: string | null;
  steamLinked: boolean;
}) {
  const { t } = useI18n();
  const { user, setUser } = useAuth();
  const security = useAuthSecurityConfig();
  const [isStarting, setIsStarting] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [message, setMessage] = useState(
    steamAuthStatus === "error"
      ? t("profile.steamLinkCallbackFailed")
      : ""
  );
  const [confirmUnlink, setConfirmUnlink] = useState(false);

  const currentSteamLinked = user?.steam_linked ?? steamLinked;
  const currentSteamId = user?.steam_id ?? steamId;
  const steamLinkEnabled = security.status === "ready" && security.config?.steam_login_enabled === true;

  async function startLink() {
    if (isStarting || currentSteamLinked || !steamLinkEnabled) {
      return;
    }
    setIsStarting(true);
    setMessage("");
    try {
      const response = await platformApiRequest<SteamAuthStartResponse>("/auth/steam/link/start", {
        method: "POST",
        body: JSON.stringify({ return_to: steamCompletionPath("/profile/me?tab=account", "link") })
      });
      window.location.assign(response.authorization_url);
    } catch (error) {
      setMessage(platformApiMessage(error, t("profile.steamLinkStartFailed")));
      setIsStarting(false);
    }
  }

  async function unlinkSteam() {
    if (isSubmitting || !canUnlinkSteam || !currentSteamLinked) {
      return;
    }
    setIsSubmitting(true);
    setMessage("");
    try {
      const updatedUser = await platformApiRequest<PlatformUser>("/auth/identities/steam", { method: "DELETE" });
      setUser(updatedUser);
      setConfirmUnlink(false);
    } catch (error) {
      setMessage(platformApiMessage(error, t("profile.steamUnlinkFailed")));
      setConfirmUnlink(false);
    } finally {
      setIsSubmitting(false);
    }
  }

  return (
    <SecurityLine icon={<SteamIcon size={20} aria-hidden="true" />} title={t("profile.steamTitle")}
      value={currentSteamLinked ? currentSteamId ?? t("profile.steamLinked") : t("profile.steamNotLinked")}
      action={currentSteamLinked ? canUnlinkSteam && (
        <button type="button" aria-label={t(confirmUnlink ? "common.cancel" : "profile.steamUnlinkAction")} aria-expanded={confirmUnlink}
          disabled={isSubmitting} onClick={() => setConfirmUnlink(!confirmUnlink)}>
          {t(confirmUnlink ? "common.cancel" : "profile.unlink")}
        </button>
      ) : (
        <button type="button" aria-label={t("profile.steamLinkAction")} disabled={isStarting || !steamLinkEnabled}
          onClick={() => void startLink()}>
          {t(isStarting ? "auth.steamStarting" : "profile.link")}
        </button>
      )}>
      {currentSteamLinked && !canUnlinkSteam && <small>{t("profile.steamUnlinkRequiresPassword")}</small>}
      {currentSteamLinked && canUnlinkSteam && confirmUnlink && (
        <div>
          <small>{t("profile.steamUnlinkWarning")}</small>
          <div className="security-actions">
            <button disabled={isSubmitting} onClick={() => setConfirmUnlink(false)} type="button">{t("common.no")}</button>
            <button disabled={isSubmitting} onClick={() => void unlinkSteam()} type="button">
              {t(isSubmitting ? "common.saving" : "common.yes")}
            </button>
          </div>
        </div>
      )}
      {steamAuthStatus === "success" && currentSteamLinked && <span role="status">{t("profile.steamLinkSuccess")}</span>}
      {message && <span role="alert">{message}</span>}
    </SecurityLine>
  );
}
