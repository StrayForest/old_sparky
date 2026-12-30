"use client";

import { useState } from "react";
import { KeyRound, LockKeyhole, Save } from "lucide-react";
import { PasswordResetForm } from "@/components/auth/auth-lifecycle-forms";
import { useAuth } from "@/components/auth/auth-provider";
import { useI18n } from "@/components/i18n-provider";
import { AccountEmailIdentity, AccountSteamIdentity, SecurityLine } from "@/components/profile/account-identities";
import { platformApiMessage, updateCurrentAccountSecurity } from "@/lib/platform-api";

export function AccountProfileTab({ handle, steamAuthStatus }: {
  handle: string;
  steamAuthStatus?: "error" | "success";
}) {
  const { setUser, user } = useAuth();
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const [securitySaveState, setSecuritySaveState] = useState<"idle" | "saving" | "saved" | "error">("idle");
  const [securityMessage, setSecurityMessage] = useState("");

  async function saveAccountSecurity(
    currentPassword: string,
    newPassword: string
  ): Promise<string | null> {
    try {
      const updatedUser = await updateCurrentAccountSecurity({
        current_password: currentPassword,
        email: null,
        new_password: newPassword,
      });
      setUser(updatedUser);
      return null;
    } catch (error) {
      return platformApiMessage(
        error,
        t("profile.passwordFailure")
      );
    }
  }

  async function requestSecuritySave(form: HTMLFormElement) {
    if (securitySaveState === "saving") {
      return;
    }

    const formData = new FormData(form);
    const currentPassword = String(formData.get("current_password") ?? "");
    const newPassword = String(formData.get("new_password") ?? "");
    const confirmPassword = String(formData.get("confirm_password") ?? "");

    if (!currentPassword) {
      setSecuritySaveState("error");
      setSecurityMessage(t("profile.confirmCurrentPasswordRequired"));
      return;
    }
    if (newPassword.length < 10) {
      setSecuritySaveState("error");
      setSecurityMessage(
        t("profile.passwordTooShort")
      );
      return;
    }
    if (newPassword !== confirmPassword) {
      setSecuritySaveState("error");
      setSecurityMessage(t("profile.passwordMismatch"));
      return;
    }

    setSecuritySaveState("saving");
    setSecurityMessage("");
    const failureMessage = await saveAccountSecurity(
      currentPassword,
      newPassword
    );
    if (failureMessage) {
      setSecuritySaveState("error");
      setSecurityMessage(failureMessage);
      return;
    }

    form.reset();
    setSecurityMessage("");
    setSecuritySaveState("saved");
  }

  function resetSecurityFeedback() {
    if (securitySaveState === "saving") return;
    if (securitySaveState !== "idle") {
      setSecuritySaveState("idle");
    }
    if (securityMessage) {
      setSecurityMessage("");
    }
  }

  return (
    <div className="profile-security">
      <AccountEmailIdentity email={user?.email ?? null} hasPassword={user?.has_password === true} onLinked={setUser} />
      <AccountSteamIdentity
        canUnlinkSteam={user?.can_unlink_steam === true}
        steamAuthStatus={steamAuthStatus}
        steamId={user?.steam_id ?? null}
        steamLinked={user?.steam_linked === true}
      />
      <SecurityLine icon={<LockKeyhole size={20} aria-hidden="true" />} title={t("auth.password")}
        value={t(user?.has_password === undefined ? "common.loading" : user.has_password ? "profile.passwordSet" : "profile.passwordMissing")}
        action={
          <button type="button" data-testid="profile-edit-password" aria-expanded={expanded}
            disabled={securitySaveState === "saving" || user?.has_password === undefined || (!user.has_password && !user.email)}
            aria-label={t(expanded ? "common.cancel" : user?.has_password ? "auth.resetPassword" : "profile.setPassword")}
            onClick={() => { resetSecurityFeedback(); setExpanded(!expanded); }}>
            {t(expanded ? "common.cancel" : user?.has_password ? "common.edit" : "profile.add")}
          </button>
        }>
        {user?.has_password === false && !user.email && <small>{t("profile.passwordlessCopy")}</small>}
        {expanded && user?.has_password === false && user.email &&
          <PasswordResetForm account={{ email: user.email, onComplete: () => setExpanded(false) }} />}
        {expanded && user?.has_password && (
          <form
            autoComplete="on"
            id="account-password-change-form"
            method="post"
            name="account-password-change-form"
            onSubmit={(event) => {
              event.preventDefault();
              void requestSecuritySave(event.currentTarget);
            }}
          >
            <input
              autoComplete="username"
              className="sr-only"
              defaultValue={user?.email ?? handle}
              id="account-username"
              name="username"
              tabIndex={-1}
              type="text"
            />
            <div className="account-security-fields">
              <label className="field account-field" htmlFor="current-password">
                <span className="label">{t("profile.currentPassword")}</span>
                <span className="account-input-wrap">
                  <KeyRound aria-hidden="true" size={18} />
                  <input
                    autoComplete="current-password"
                    className="input account-input"
                    id="current-password"
                    maxLength={128}
                    name="current_password"
                    onInput={resetSecurityFeedback}
                    required
                    type="password"
                  />
                </span>
              </label>
              <label className="field account-field" htmlFor="new-password">
                <span className="label">{t("auth.newPassword")}</span>
                <span className="account-input-wrap">
                  <KeyRound aria-hidden="true" size={18} />
                  <input
                    autoComplete="new-password"
                    className="input account-input"
                    id="new-password"
                    maxLength={128}
                    minLength={10}
                    name="new_password"
                    onInput={resetSecurityFeedback}
                    placeholder={t("profile.passwordMinimum")}
                    required
                    type="password"
                  />
                </span>
              </label>
              <label className="field account-field" htmlFor="confirm-password">
                <span className="label">{t("auth.confirmNewPassword")}</span>
                <span className="account-input-wrap">
                  <KeyRound aria-hidden="true" size={18} />
                  <input
                    autoComplete="new-password"
                    className="input account-input"
                    id="confirm-password"
                    maxLength={128}
                    minLength={10}
                    name="confirm_password"
                    onInput={resetSecurityFeedback}
                    required
                    type="password"
                  />
                </span>
              </label>
            </div>
            {securityMessage && securitySaveState === "error" ? (
              <div role="alert" data-testid="profile-security-validation">{securityMessage}</div>
            ) : null}
            {securitySaveState === "saved" ? (
              <div
                aria-live="polite"
                className="account-help"
                data-testid="profile-password-change-success"
                role="status"
              >
                {t("profile.passwordChanged")}.
              </div>
            ) : null}
            <div className="security-actions">
              <button
                data-testid="profile-save-security-button"
                disabled={securitySaveState === "saving"}
                type="submit"
              >
                <Save size={18} />
                {securitySaveState === "saving"
                  ? t("common.saving")
                  : securitySaveState === "saved"
                    ? t("profile.passwordChanged")
                    : t("auth.resetPassword")}
              </button>
            </div>
          </form>
        )}
      </SecurityLine>
    </div>
  );
}
