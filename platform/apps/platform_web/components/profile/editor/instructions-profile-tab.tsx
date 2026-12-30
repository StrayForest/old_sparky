import { ChevronDown, Crown, Gamepad2, UserRound } from "lucide-react";
import { useI18n } from "@/components/i18n-provider";
import type { ProfileTabId } from "@/lib/profile-model";

const shortcuts = { tournament: Gamepad2, captain: Crown, personal: UserRound };

export function InstructionsProfileTab({ onSelect }: { onSelect: (tab: ProfileTabId) => void }) {
  const { t } = useI18n();

  function shortcut(tab: keyof typeof shortcuts) {
    const Icon = shortcuts[tab];
    return (
      <button type="button" onClick={() => {
        onSelect(tab);
        document.getElementById("tab-" + tab)?.focus();
      }}>
        <Icon size={16} aria-hidden="true" />{t("profile." + tab)}
      </button>
    );
  }

  return (
    <div className="profile-instructions">
      <details>
        <summary>{t("profile.tournament")}<ChevronDown size={19} aria-hidden="true" /></summary>
        <p><strong>{t("profile.instructions.deadline")}</strong></p>
        <p><em>{t("profile.instructions.reminder")}</em></p>
      </details>
      <details>
        <summary>{t("profile.captain")}<ChevronDown size={19} aria-hidden="true" /></summary>
        <p><strong>{t("profile.instructions.appointment")}</strong></p>
        <p>{t("profile.instructions.captainRole")}</p>
        <p>{t("profile.instructions.section")} {shortcut("tournament")} {t("profile.instructions.chance")}</p>
        <p><em>{t("profile.instructions.chanceNote")}</em></p>
        <p>{t("profile.instructions.section")} {shortcut("captain")} {t("profile.instructions.preferences")}</p>
        <p><strong>{t("profile.instructions.balance")}</strong></p>
        <p><strong>{t("profile.instructions.limits")}</strong></p>
        <p>{t("profile.instructions.ifEmpty")} {shortcut("captain")} {t("profile.instructions.noPreferences")}</p>
      </details>
      <details>
        <summary>{t("profile.personal")}<ChevronDown size={19} aria-hidden="true" /></summary>
        <p>{t("profile.instructions.section")} {shortcut("personal")} {t("profile.instructions.contacts")}</p>
        <p>{t("profile.instructions.visibility")}</p>
      </details>
      <details>
        <summary>{t("profile.instructions.substitution")}<ChevronDown size={19} aria-hidden="true" /></summary>
        <p><strong>{t("profile.instructions.reserve")}</strong></p>
        <p>{t("profile.instructions.noMoreReserves")}</p>
      </details>
    </div>
  );
}
